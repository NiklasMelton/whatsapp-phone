/*
 * wp_sco_bridge.c - Low-latency Bluetooth SCO <-> PipeWire/PulseAudio bridge
 *
 * Connects a Bluetooth HFP SCO socket (CVSD 8 kHz or mSBC 16 kHz wideband)
 * to permanent PipeWire virtual devices (whatsapp_handset_sink.monitor and
 * whatsapp_mic_sink) via libpulse async streams (PA_STREAM_ADJUST_LATENCY)
 * + libsbc.
 *
 * Low-latency design:
 *   1. Async libpulse streams with PA_STREAM_ADJUST_LATENCY and strictly
 *      capped maxlength/tlength/fragsize (no 2s defaults or 4 MiB ringbuffers).
 *   2. Bounded downlink ringbuffer with high-water trimming (never > ~45 ms)
 *      and prime hysteresis (~15 ms) to absorb PipeWire quantum jitter cleanly.
 *   3. Single-threaded poll() SCO I/O loop with small SO_SNDBUF and O_NONBLOCK:
 *      TX packets are paced 1:1 to incoming SCO RX packets (locked directly to
 *      the Bluetooth piconet clock, matching hardware packet size on CVSD),
 *      with a monotonic-clock fallback if RX is temporarily absent.
 *   4. Non-blocking uplink writes bounded by pa_stream_writable_size(), so
 *      clock drift or paused sinks drop excess instead of accumulating lag.
 *
 * Build: make -C native/sco_bridge
 * Usage: wp-sco-bridge --bdaddr AA:BB:CC:DD:EE:FF --codec cvsd|msbc \
 *            --sink-monitor whatsapp_handset_sink.monitor \
 *            --source whatsapp_mic_sink
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#include <bluetooth/bluetooth.h>
#include <bluetooth/sco.h>
#include <pulse/pulseaudio.h>
#include <sbc/sbc.h>

#ifndef BT_VOICE_CVSD_16BIT
#define BT_VOICE_CVSD_16BIT 0x0060
#endif

#ifndef BT_VOICE_TRANSPARENT
#define BT_VOICE_TRANSPARENT 0x0003
#endif

#define MSBC_PACKET_LEN 60
#define MSBC_FRAME_LEN 57
#define MSBC_PCM_BYTES 240 /* 120 samples * 2 bytes @ 16 kHz = 7.5 ms */

/* Bounded latency targets (milliseconds) */
#define PA_CAPTURE_FRAG_MS 10
#define PA_CAPTURE_MAX_MS 60
#define PA_PLAYBACK_PREBUF_MS 20
#define PA_PLAYBACK_TLENGTH_MS 35
#define PA_PLAYBACK_MINREQ_MS 10
#define PA_PLAYBACK_MAX_MS 80

#define DL_PRIME_MS 25
#define DL_TARGET_MS 25
#define DL_MAX_MS 55
#define DL_CAP_MS 100

/* Max buffer size: 80 ms @ 16 kHz S16LE mono = 2560 bytes (round up to 4096) */
#define DL_RB_STORAGE 4096

static atomic_bool g_running = true;

static void handle_signal(int sig) {
    (void)sig;
    atomic_store(&g_running, false);
}

static uint64_t monotonic_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static size_t ms_to_bytes(uint32_t rate, uint32_t ms) {
    /* S16LE mono = 2 bytes/sample; always keep 2-byte aligned */
    size_t b = ((size_t)rate * 2U * (size_t)ms) / 1000U;
    return b & ~(size_t)1U;
}

typedef struct {
    pthread_mutex_t lock;
    uint8_t data[DL_RB_STORAGE];
    size_t cap;
    size_t head;
    size_t tail;
    size_t len;
    size_t prime_bytes;
    size_t target_bytes;
    size_t max_bytes;
    bool primed;
    uint64_t dropped_bytes;
    uint64_t underruns;
} dl_ringbuf_t;

static void dl_rb_init(dl_ringbuf_t *rb, uint32_t rate) {
    memset(rb, 0, sizeof(*rb));
    pthread_mutex_init(&rb->lock, NULL);
    rb->cap = ms_to_bytes(rate, DL_CAP_MS);
    if (rb->cap > DL_RB_STORAGE) {
        rb->cap = DL_RB_STORAGE;
    }
    rb->prime_bytes = ms_to_bytes(rate, DL_PRIME_MS);
    rb->target_bytes = ms_to_bytes(rate, DL_TARGET_MS);
    rb->max_bytes = ms_to_bytes(rate, DL_MAX_MS);
    rb->primed = false;
}

static void dl_rb_destroy(dl_ringbuf_t *rb) {
    pthread_mutex_destroy(&rb->lock);
}

static void dl_rb_clear(dl_ringbuf_t *rb) {
    pthread_mutex_lock(&rb->lock);
    rb->head = 0;
    rb->tail = 0;
    rb->len = 0;
    rb->primed = false;
    pthread_mutex_unlock(&rb->lock);
}

static void dl_rb_discard_oldest_locked(dl_ringbuf_t *rb, size_t count) {
    if (count > rb->len) {
        count = rb->len;
    }
    /* Keep S16LE 2-byte sample alignment */
    count &= ~(size_t)1U;
    rb->head = (rb->head + count) % rb->cap;
    rb->len -= count;
    rb->dropped_bytes += count;
}

static void dl_rb_push(dl_ringbuf_t *rb, const uint8_t *src, size_t n) {
    if (n == 0) {
        return;
    }
    pthread_mutex_lock(&rb->lock);

    /* If a single incoming chunk is larger than max_bytes, keep only its newest tail */
    if (n > rb->max_bytes) {
        size_t skip = (n - rb->target_bytes) & ~(size_t)1U;
        src += skip;
        n -= skip;
        rb->dropped_bytes += skip;
    }

    /* Ensure room in physical ringbuffer */
    if (rb->len + n > rb->cap) {
        size_t need = (rb->len + n) - rb->cap;
        if (need & 1U) {
            need++;
        }
        dl_rb_discard_oldest_locked(rb, need);
    }

    size_t first = rb->cap - rb->tail;
    if (first > n) {
        first = n;
    }
    memcpy(rb->data + rb->tail, src, first);
    if (n > first) {
        memcpy(rb->data, src + first, n - first);
    }
    rb->tail = (rb->tail + n) % rb->cap;
    rb->len += n;

    /* Hard latency cap: if backlog exceeds max_bytes, trim down to target_bytes */
    if (rb->len > rb->max_bytes) {
        size_t excess = rb->len - rb->target_bytes;
        dl_rb_discard_oldest_locked(rb, excess);
    }

    if (!rb->primed && rb->len >= rb->prime_bytes) {
        rb->primed = true;
    }

    pthread_mutex_unlock(&rb->lock);
}

static void dl_rb_pop_or_silence(dl_ringbuf_t *rb, uint8_t *dst, size_t n) {
    pthread_mutex_lock(&rb->lock);

    if (!rb->primed) {
        if (rb->len >= rb->prime_bytes) {
            rb->primed = true;
        } else {
            pthread_mutex_unlock(&rb->lock);
            memset(dst, 0, n);
            return;
        }
    }

    if (rb->len < n) {
        /* Drain whatever remains, zero-pad, and re-arm priming to avoid click storms */
        size_t avail = rb->len & ~(size_t)1U;
        if (avail > 0) {
            size_t first = rb->cap - rb->head;
            if (first > avail) {
                first = avail;
            }
            memcpy(dst, rb->data + rb->head, first);
            if (avail > first) {
                memcpy(dst + first, rb->data, avail - first);
            }
            rb->head = (rb->head + avail) % rb->cap;
            rb->len -= avail;
        }
        memset(dst + avail, 0, n - avail);
        rb->primed = false;
        rb->underruns++;
        pthread_mutex_unlock(&rb->lock);
        return;
    }

    size_t first = rb->cap - rb->head;
    if (first > n) {
        first = n;
    }
    memcpy(dst, rb->data + rb->head, first);
    if (n > first) {
        memcpy(dst + first, rb->data, n - first);
    }
    rb->head = (rb->head + n) % rb->cap;
    rb->len -= n;

    pthread_mutex_unlock(&rb->lock);
}

static void dl_rb_stats(dl_ringbuf_t *rb, size_t *out_len, uint64_t *out_drop, uint64_t *out_underrun) {
    pthread_mutex_lock(&rb->lock);
    *out_len = rb->len;
    *out_drop = rb->dropped_bytes;
    *out_underrun = rb->underruns;
    pthread_mutex_unlock(&rb->lock);
}

typedef struct {
    pa_threaded_mainloop *ml;
    pa_context *pa_ctx;
    pa_stream *pa_capture;  /* Reads from whatsapp_handset_sink.monitor -> dl_rb -> SCO TX */
    pa_stream *pa_playback; /* SCO RX -> writes to whatsapp_mic_sink */
    pa_sample_spec ss;
    dl_ringbuf_t dl_rb;
    bool ml_started;
    bool pa_failed;
    uint64_t ul_written_bytes;
    uint64_t ul_dropped_bytes;
    int32_t rx_peak;
} pa_bridge_t;

static const uint8_t MSBC_H2_SEQ[4] = {0x08, 0x38, 0xC8, 0xF8};

static bool is_msbc_h2_seq(uint8_t b) {
    return b == 0x08 || b == 0x38 || b == 0xC8 || b == 0xF8;
}

static void on_context_state(pa_context *c, void *userdata) {
    pa_bridge_t *pb = (pa_bridge_t *)userdata;
    pa_context_state_t st = pa_context_get_state(c);
    if (st == PA_CONTEXT_READY || st == PA_CONTEXT_FAILED || st == PA_CONTEXT_TERMINATED) {
        if (st != PA_CONTEXT_READY) {
            pb->pa_failed = true;
            atomic_store(&g_running, false);
        }
        pa_threaded_mainloop_signal(pb->ml, 0);
    }
}

static void on_stream_state(pa_stream *s, void *userdata) {
    pa_bridge_t *pb = (pa_bridge_t *)userdata;
    pa_stream_state_t st = pa_stream_get_state(s);
    if (st == PA_STREAM_READY || st == PA_STREAM_FAILED || st == PA_STREAM_TERMINATED) {
        if (st != PA_STREAM_READY) {
            pb->pa_failed = true;
            atomic_store(&g_running, false);
        }
        pa_threaded_mainloop_signal(pb->ml, 0);
    }
}

static void on_capture_read(pa_stream *s, size_t length, void *userdata) {
    (void)length;
    pa_bridge_t *pb = (pa_bridge_t *)userdata;

    while (pa_stream_readable_size(s) > 0) {
        const void *data = NULL;
        size_t nbytes = 0;
        if (pa_stream_peek(s, &data, &nbytes) < 0) {
            fprintf(stderr, "ERROR pa_stream_peek: %s\n",
                    pa_strerror(pa_context_errno(pb->pa_ctx)));
            atomic_store(&g_running, false);
            break;
        }
        if (nbytes == 0) {
            break;
        }
        if (data != NULL) {
            dl_rb_push(&pb->dl_rb, (const uint8_t *)data, nbytes);
        }
        /* Always drop even on holes (data == NULL && nbytes > 0) */
        pa_stream_drop(s);
    }
}

static int pa_bridge_init(
    pa_bridge_t *pb,
    uint32_t rate,
    const char *sink_monitor,
    const char *mic_sink
) {
    memset(pb, 0, sizeof(*pb));
    pb->ss.format = PA_SAMPLE_S16LE;
    pb->ss.rate = rate;
    pb->ss.channels = 1;
    dl_rb_init(&pb->dl_rb, rate);

    pb->ml = pa_threaded_mainloop_new();
    if (!pb->ml) {
        fprintf(stderr, "ERROR pa_threaded_mainloop_new failed\n");
        return -1;
    }

    pa_mainloop_api *api = pa_threaded_mainloop_get_api(pb->ml);
    pb->pa_ctx = pa_context_new(api, "whatsapp-phone");
    if (!pb->pa_ctx) {
        fprintf(stderr, "ERROR pa_context_new failed\n");
        return -1;
    }

    pa_context_set_state_callback(pb->pa_ctx, on_context_state, pb);

    if (pa_threaded_mainloop_start(pb->ml) < 0) {
        fprintf(stderr, "ERROR pa_threaded_mainloop_start failed\n");
        return -1;
    }
    pb->ml_started = true;

    pa_threaded_mainloop_lock(pb->ml);

    if (pa_context_connect(pb->pa_ctx, NULL, PA_CONTEXT_NOFLAGS, NULL) < 0) {
        fprintf(stderr, "ERROR pa_context_connect: %s\n",
                pa_strerror(pa_context_errno(pb->pa_ctx)));
        pa_threaded_mainloop_unlock(pb->ml);
        return -1;
    }

    for (;;) {
        pa_context_state_t st = pa_context_get_state(pb->pa_ctx);
        if (st == PA_CONTEXT_READY) {
            break;
        }
        if (!PA_CONTEXT_IS_GOOD(st)) {
            fprintf(stderr, "ERROR PulseAudio context failed: %s\n",
                    pa_strerror(pa_context_errno(pb->pa_ctx)));
            pa_threaded_mainloop_unlock(pb->ml);
            return -1;
        }
        pa_threaded_mainloop_wait(pb->ml);
    }

    pa_stream_flags_t common_flags =
        PA_STREAM_ADJUST_LATENCY |
        PA_STREAM_INTERPOLATE_TIMING |
        PA_STREAM_AUTO_TIMING_UPDATE;

    /* 1. Capture stream: whatsapp_handset_sink.monitor -> SCO TX */
    pb->pa_capture = pa_stream_new(pb->pa_ctx, "SCO Downlink", &pb->ss, NULL);
    if (!pb->pa_capture) {
        fprintf(stderr, "ERROR pa_stream_new(capture): %s\n",
                pa_strerror(pa_context_errno(pb->pa_ctx)));
        pa_threaded_mainloop_unlock(pb->ml);
        return -1;
    }
    pa_stream_set_state_callback(pb->pa_capture, on_stream_state, pb);
    pa_stream_set_read_callback(pb->pa_capture, on_capture_read, pb);

    pa_buffer_attr cap_ba = {
        .maxlength = (uint32_t)ms_to_bytes(rate, PA_CAPTURE_MAX_MS),
        .tlength = (uint32_t)-1,
        .prebuf = (uint32_t)-1,
        .minreq = (uint32_t)-1,
        .fragsize = (uint32_t)ms_to_bytes(rate, PA_CAPTURE_FRAG_MS),
    };
    if (pa_stream_connect_record(pb->pa_capture, sink_monitor, &cap_ba, common_flags) < 0) {
        fprintf(stderr, "ERROR pa_stream_connect_record(%s): %s\n",
                sink_monitor, pa_strerror(pa_context_errno(pb->pa_ctx)));
        pa_threaded_mainloop_unlock(pb->ml);
        return -1;
    }

    for (;;) {
        pa_stream_state_t st = pa_stream_get_state(pb->pa_capture);
        if (st == PA_STREAM_READY) {
            break;
        }
        if (!PA_STREAM_IS_GOOD(st)) {
            fprintf(stderr, "ERROR capture stream (%s) failed: %s\n",
                    sink_monitor, pa_strerror(pa_context_errno(pb->pa_ctx)));
            pa_threaded_mainloop_unlock(pb->ml);
            return -1;
        }
        pa_threaded_mainloop_wait(pb->ml);
    }

    /* 2. Playback stream: SCO RX -> whatsapp_mic_sink */
    pb->pa_playback = pa_stream_new(pb->pa_ctx, "SCO Uplink", &pb->ss, NULL);
    if (!pb->pa_playback) {
        fprintf(stderr, "ERROR pa_stream_new(playback): %s\n",
                pa_strerror(pa_context_errno(pb->pa_ctx)));
        pa_threaded_mainloop_unlock(pb->ml);
        return -1;
    }
    pa_stream_set_state_callback(pb->pa_playback, on_stream_state, pb);

    pa_buffer_attr play_ba = {
        .maxlength = (uint32_t)ms_to_bytes(rate, PA_PLAYBACK_MAX_MS),
        .tlength = (uint32_t)ms_to_bytes(rate, PA_PLAYBACK_TLENGTH_MS),
        .prebuf = (uint32_t)ms_to_bytes(rate, PA_PLAYBACK_PREBUF_MS),
        .minreq = (uint32_t)ms_to_bytes(rate, PA_PLAYBACK_MINREQ_MS),
        .fragsize = (uint32_t)-1,
    };
    if (pa_stream_connect_playback(pb->pa_playback, mic_sink, &play_ba, common_flags, NULL, NULL) < 0) {
        fprintf(stderr, "ERROR pa_stream_connect_playback(%s): %s\n",
                mic_sink, pa_strerror(pa_context_errno(pb->pa_ctx)));
        pa_threaded_mainloop_unlock(pb->ml);
        return -1;
    }

    for (;;) {
        pa_stream_state_t st = pa_stream_get_state(pb->pa_playback);
        if (st == PA_STREAM_READY) {
            break;
        }
        if (!PA_STREAM_IS_GOOD(st)) {
            fprintf(stderr, "ERROR playback stream (%s) failed: %s\n",
                    mic_sink, pa_strerror(pa_context_errno(pb->pa_ctx)));
            pa_threaded_mainloop_unlock(pb->ml);
            return -1;
        }
        pa_threaded_mainloop_wait(pb->ml);
    }

    const pa_buffer_attr *eff_cap = pa_stream_get_buffer_attr(pb->pa_capture);
    const pa_buffer_attr *eff_play = pa_stream_get_buffer_attr(pb->pa_playback);
    if (eff_cap && eff_play) {
        fprintf(stderr,
                "INFO PA streams ready rate=%u cap(frag=%u,max=%u) "
                "play(tlen=%u,prebuf=%u,minreq=%u,max=%u)\n",
                rate, eff_cap->fragsize, eff_cap->maxlength,
                eff_play->tlength, eff_play->prebuf, eff_play->minreq, eff_play->maxlength);
        fflush(stderr);
    }

    pa_threaded_mainloop_unlock(pb->ml);
    return 0;
}

static void pa_bridge_write_uplink(pa_bridge_t *pb, const uint8_t *pcm, size_t len) {
    if (len == 0 || !pb->pa_playback) {
        return;
    }
    /* Track peak S16LE sample amplitude for diagnostics */
    for (size_t i = 0; i + 1 < len; i += 2) {
        int16_t s = (int16_t)((uint16_t)pcm[i] | ((uint16_t)pcm[i + 1] << 8));
        int32_t a = (s < 0) ? -(int32_t)s : (int32_t)s;
        if (a > pb->rx_peak) {
            pb->rx_peak = a;
        }
    }

    pa_threaded_mainloop_lock(pb->ml);
    if (pa_stream_get_state(pb->pa_playback) != PA_STREAM_READY) {
        pa_threaded_mainloop_unlock(pb->ml);
        return;
    }

    size_t writable = pa_stream_writable_size(pb->pa_playback);
    if (writable == (size_t)-1) {
        pa_threaded_mainloop_unlock(pb->ml);
        return;
    }

    size_t to_write = len;
    if (writable < to_write) {
        /* Cap strictly to server writable window so uplink latency never grows */
        size_t drop = (to_write - writable) & ~(size_t)1U;
        if (writable & 1U) {
            writable--;
        }
        to_write = writable;
        pb->ul_dropped_bytes += (len - to_write);
        /* Keep newest portion of this frame if writing partially */
        if (to_write > 0 && drop < len) {
            pcm += (len - to_write);
        }
    }

    if (to_write > 0) {
        if (pa_stream_write(pb->pa_playback, pcm, to_write, NULL, 0, PA_SEEK_RELATIVE) < 0) {
            fprintf(stderr, "ERROR pa_stream_write: %s\n",
                    pa_strerror(pa_context_errno(pb->pa_ctx)));
            atomic_store(&g_running, false);
        } else {
            pb->ul_written_bytes += to_write;
        }
    }

    pa_threaded_mainloop_unlock(pb->ml);
}

static uint32_t pa_bridge_get_uplink_latency_ms(pa_bridge_t *pb, int *out_neg) {
    pa_usec_t usec = 0;
    int neg = 0;
    pa_threaded_mainloop_lock(pb->ml);
    if (pb->pa_playback && pa_stream_get_state(pb->pa_playback) == PA_STREAM_READY) {
        if (pa_stream_get_latency(pb->pa_playback, &usec, &neg) < 0) {
            usec = 0;
            neg = -1;
        }
    }
    pa_threaded_mainloop_unlock(pb->ml);
    if (out_neg) {
        *out_neg = neg;
    }
    return (uint32_t)(usec / 1000U);
}

static void pa_bridge_cleanup(pa_bridge_t *pb) {
    if (pb->ml) {
        if (pb->ml_started) {
            pa_threaded_mainloop_lock(pb->ml);
        }
        if (pb->pa_capture) {
            pa_stream_set_read_callback(pb->pa_capture, NULL, NULL);
            pa_stream_set_state_callback(pb->pa_capture, NULL, NULL);
            pa_stream_disconnect(pb->pa_capture);
            pa_stream_unref(pb->pa_capture);
            pb->pa_capture = NULL;
        }
        if (pb->pa_playback) {
            pa_stream_set_state_callback(pb->pa_playback, NULL, NULL);
            pa_stream_disconnect(pb->pa_playback);
            pa_stream_unref(pb->pa_playback);
            pb->pa_playback = NULL;
        }
        if (pb->pa_ctx) {
            pa_context_set_state_callback(pb->pa_ctx, NULL, NULL);
            pa_context_disconnect(pb->pa_ctx);
            pa_context_unref(pb->pa_ctx);
            pb->pa_ctx = NULL;
        }
        if (pb->ml_started) {
            pa_threaded_mainloop_unlock(pb->ml);
            pa_threaded_mainloop_stop(pb->ml);
            pb->ml_started = false;
        }
        pa_threaded_mainloop_free(pb->ml);
        pb->ml = NULL;
    }
    dl_rb_destroy(&pb->dl_rb);
}

static int connect_sco(const char *bdaddr_str, bool use_msbc, int *out_mtu) {
    int fd = socket(AF_BLUETOOTH, SOCK_SEQPACKET, BTPROTO_SCO);
    if (fd < 0) {
        fprintf(stderr, "ERROR socket(BTPROTO_SCO): %s\n", strerror(errno));
        return -1;
    }

    struct bt_voice voice;
    memset(&voice, 0, sizeof(voice));
    voice.setting = use_msbc ? BT_VOICE_TRANSPARENT : BT_VOICE_CVSD_16BIT;
    if (setsockopt(fd, SOL_BLUETOOTH, BT_VOICE, &voice, sizeof(voice)) < 0) {
        fprintf(stderr, "ERROR setsockopt(BT_VOICE=0x%04x): %s\n", voice.setting, strerror(errno));
        close(fd);
        return -1;
    }

    /* Keep kernel SCO socket queues lean (default 212 KB = ~13s of CVSD lag!) */
    int sndbuf = 2048;
    int rcvbuf = 4096;
    setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &sndbuf, sizeof(sndbuf));
    setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));

    struct sockaddr_sco addr;
    memset(&addr, 0, sizeof(addr));
    addr.sco_family = AF_BLUETOOTH;
    if (str2ba(bdaddr_str, &addr.sco_bdaddr) < 0) {
        fprintf(stderr, "ERROR invalid bdaddr: %s\n", bdaddr_str);
        close(fd);
        return -1;
    }

    struct timeval tv = {.tv_sec = 5, .tv_usec = 0};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        fprintf(stderr, "ERROR connect(SCO %s): %s\n", bdaddr_str, strerror(errno));
        close(fd);
        return -1;
    }

    /* Non-blocking for poll()-driven real-time I/O */
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags >= 0) {
        fcntl(fd, F_SETFL, flags | O_NONBLOCK);
    }

    struct sco_options opts;
    socklen_t optlen = sizeof(opts);
    memset(&opts, 0, sizeof(opts));
    if (getsockopt(fd, SOL_SCO, SCO_OPTIONS, &opts, &optlen) == 0 && opts.mtu > 0) {
        *out_mtu = opts.mtu;
    } else {
        *out_mtu = use_msbc ? MSBC_PACKET_LEN : 48;
    }

    return fd;
}

typedef struct {
    sbc_t sbc_enc;
    sbc_t sbc_dec;
    bool ready;
    uint8_t tx_seq_idx;
    uint8_t rx_accum[MSBC_PACKET_LEN * 3];
    size_t rx_len;
} msbc_state_t;

static int send_one_sco_packet(
    int sco_fd,
    pa_bridge_t *pb,
    bool use_msbc,
    size_t cvsd_pkt_len,
    msbc_state_t *msbc,
    uint64_t *tx_pkts,
    uint64_t *tx_eagain
) {
    uint8_t pcm_buf[MSBC_PCM_BYTES];
    uint8_t pkt_buf[MSBC_PACKET_LEN];

    if (!use_msbc) {
        dl_rb_pop_or_silence(&pb->dl_rb, pcm_buf, cvsd_pkt_len);
        ssize_t sent = send(sco_fd, pcm_buf, cvsd_pkt_len, MSG_DONTWAIT);
        if (sent < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                (*tx_eagain)++;
                return 0; /* Drop rather than queuing backlog */
            }
            if (errno == EINTR) {
                return 0;
            }
            fprintf(stderr, "INFO SCO send ended: %s\n", strerror(errno));
            return -1;
        }
        (*tx_pkts)++;
        return 1;
    }

    dl_rb_pop_or_silence(&pb->dl_rb, pcm_buf, MSBC_PCM_BYTES);
    ssize_t encoded = 0;
    pkt_buf[0] = 0x01;
    pkt_buf[1] = MSBC_H2_SEQ[msbc->tx_seq_idx & 0x03];
    msbc->tx_seq_idx++;
    ssize_t consumed = sbc_encode(
        &msbc->sbc_enc,
        pcm_buf,
        MSBC_PCM_BYTES,
        pkt_buf + 2,
        MSBC_FRAME_LEN,
        &encoded
    );
    pkt_buf[MSBC_PACKET_LEN - 1] = 0x00;
    if (consumed <= 0 || encoded != MSBC_FRAME_LEN) {
        return 0;
    }

    ssize_t sent = send(sco_fd, pkt_buf, MSBC_PACKET_LEN, MSG_DONTWAIT);
    if (sent < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            (*tx_eagain)++;
            return 0;
        }
        if (errno == EINTR) {
            return 0;
        }
        fprintf(stderr, "INFO SCO send(msbc) ended: %s\n", strerror(errno));
        return -1;
    }
    (*tx_pkts)++;
    return 1;
}

static void decode_msbc_rx(pa_bridge_t *pb, msbc_state_t *msbc, const uint8_t *data, size_t n) {
    uint8_t pcm_buf[MSBC_PCM_BYTES];

    if (msbc->rx_len + n > sizeof(msbc->rx_accum)) {
        msbc->rx_len = 0;
    }
    if (n <= sizeof(msbc->rx_accum)) {
        memcpy(msbc->rx_accum + msbc->rx_len, data, n);
        msbc->rx_len += n;
    }

    while (msbc->rx_len >= MSBC_PACKET_LEN) {
        /* Locate H2 header (0x01, seq) + mSBC syncword (0xAD) */
        size_t pos = 0;
        bool found = false;
        for (; pos + 3 <= msbc->rx_len; pos++) {
            if (msbc->rx_accum[pos] == 0x01 &&
                is_msbc_h2_seq(msbc->rx_accum[pos + 1]) &&
                msbc->rx_accum[pos + 2] == 0xAD) {
                found = true;
                break;
            }
        }

        if (!found) {
            /* Corrupted packet: emit 7.5 ms silence PLC and advance one packet */
            memset(pcm_buf, 0, sizeof(pcm_buf));
            pa_bridge_write_uplink(pb, pcm_buf, sizeof(pcm_buf));
            size_t drop = (msbc->rx_len >= MSBC_PACKET_LEN) ? MSBC_PACKET_LEN : msbc->rx_len;
            memmove(msbc->rx_accum, msbc->rx_accum + drop, msbc->rx_len - drop);
            msbc->rx_len -= drop;
            continue;
        }

        if (pos > 0) {
            memmove(msbc->rx_accum, msbc->rx_accum + pos, msbc->rx_len - pos);
            msbc->rx_len -= pos;
        }
        if (msbc->rx_len < MSBC_PACKET_LEN) {
            break;
        }

        size_t decoded = 0;
        ssize_t consumed = sbc_decode(
            &msbc->sbc_dec,
            msbc->rx_accum + 2,
            MSBC_FRAME_LEN,
            pcm_buf,
            sizeof(pcm_buf),
            &decoded
        );
        if (consumed <= 0 || decoded == 0) {
            memset(pcm_buf, 0, sizeof(pcm_buf));
            decoded = sizeof(pcm_buf);
        }
        pa_bridge_write_uplink(pb, pcm_buf, decoded);

        memmove(msbc->rx_accum, msbc->rx_accum + MSBC_PACKET_LEN, msbc->rx_len - MSBC_PACKET_LEN);
        msbc->rx_len -= MSBC_PACKET_LEN;
    }
}

int main(int argc, char **argv) {
    const char *bdaddr = NULL;
    const char *codec = "cvsd";
    const char *sink_monitor = "whatsapp_handset_sink.monitor";
    const char *source_name = "whatsapp_mic_sink";

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--bdaddr") == 0 && i + 1 < argc) {
            bdaddr = argv[++i];
        } else if (strcmp(argv[i], "--codec") == 0 && i + 1 < argc) {
            codec = argv[++i];
        } else if (strcmp(argv[i], "--sink-monitor") == 0 && i + 1 < argc) {
            sink_monitor = argv[++i];
        } else if (strcmp(argv[i], "--source") == 0 && i + 1 < argc) {
            source_name = argv[++i];
        }
    }

    if (!bdaddr) {
        fprintf(stderr, "Usage: %s --bdaddr AA:BB:CC:DD:EE:FF [--codec cvsd|msbc]\n", argv[0]);
        return 2;
    }

    signal(SIGINT, handle_signal);
    signal(SIGTERM, handle_signal);
    signal(SIGPIPE, SIG_IGN);

    bool use_msbc = (strcmp(codec, "msbc") == 0);
    uint32_t rate = use_msbc ? 16000 : 8000;

    msbc_state_t msbc;
    memset(&msbc, 0, sizeof(msbc));
    if (use_msbc) {
        if (sbc_init_msbc(&msbc.sbc_enc, 0) != 0 || sbc_init_msbc(&msbc.sbc_dec, 0) != 0) {
            fprintf(stderr, "ERROR sbc_init_msbc failed\n");
            return 1;
        }
        msbc.ready = true;
    }

    /* Connect PipeWire streams first so SCO starts with zero connection-delay backlog */
    pa_bridge_t pb;
    if (pa_bridge_init(&pb, rate, sink_monitor, source_name) < 0) {
        pa_bridge_cleanup(&pb);
        if (msbc.ready) {
            sbc_finish(&msbc.sbc_enc);
            sbc_finish(&msbc.sbc_dec);
        }
        return 1;
    }

    int mtu = 0;
    int sco_fd = connect_sco(bdaddr, use_msbc, &mtu);
    if (sco_fd < 0) {
        pa_bridge_cleanup(&pb);
        if (msbc.ready) {
            sbc_finish(&msbc.sbc_enc);
            sbc_finish(&msbc.sbc_dec);
        }
        return 1;
    }

    /* Discard any audio captured during the Bluetooth SCO handshake */
    dl_rb_clear(&pb.dl_rb);

    size_t cvsd_pkt_len = (mtu > 0 && mtu <= 120) ? (size_t)mtu : 48;
    cvsd_pkt_len &= ~(size_t)1U;
    if (cvsd_pkt_len < 16) {
        cvsd_pkt_len = 48;
    }

    /* Signal Python supervisor that SCO audio is live */
    printf("READY codec=%s mtu=%d\n", use_msbc ? "msbc" : "cvsd", mtu);
    fflush(stdout);

    uint64_t rx_pkts = 0;
    uint64_t tx_pkts = 0;
    uint64_t tx_eagain = 0;
    size_t tx_credit_bytes = 0;
    uint8_t sco_buf[256];

    /* Prime 1 initial packet for controllers that wait for TX before emitting RX */
    if (send_one_sco_packet(sco_fd, &pb, use_msbc, cvsd_pkt_len, &msbc, &tx_pkts, &tx_eagain) < 0) {
        atomic_store(&g_running, false);
    }

    uint64_t last_rx_ns = monotonic_ns();
    uint64_t last_fallback_tx_ns = last_rx_ns;
    /* Emit first STATS after 3s, then every 10s */
    uint64_t last_stats_ns = (last_rx_ns > 7000000000ULL) ? (last_rx_ns - 7000000000ULL) : 0;

    while (atomic_load(&g_running)) {
        struct pollfd pfd = {
            .fd = sco_fd,
            .events = POLLIN,
            .revents = 0,
        };
        int ret = poll(&pfd, 1, 15);
        if (ret < 0) {
            if (errno == EINTR) {
                continue;
            }
            fprintf(stderr, "ERROR poll(sco_fd): %s\n", strerror(errno));
            break;
        }

        if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) {
            fprintf(stderr, "INFO SCO socket closed (revents=0x%x)\n", pfd.revents);
            break;
        }

        uint64_t now_ns = monotonic_ns();

        if (pfd.revents & POLLIN) {
            for (int burst = 0; burst < 8 && atomic_load(&g_running); burst++) {
                ssize_t n = recv(sco_fd, sco_buf, sizeof(sco_buf), MSG_DONTWAIT);
                if (n < 0) {
                    if (errno == EAGAIN || errno == EWOULDBLOCK) {
                        break;
                    }
                    if (errno == EINTR) {
                        continue;
                    }
                    fprintf(stderr, "INFO SCO recv ended: %s\n", strerror(errno));
                    atomic_store(&g_running, false);
                    break;
                }
                if (n == 0) {
                    atomic_store(&g_running, false);
                    break;
                }

                rx_pkts++;
                last_rx_ns = now_ns;

                if (!use_msbc) {
                    size_t rx_even = (size_t)n & ~(size_t)1U;
                    if (rx_even > 0) {
                        pa_bridge_write_uplink(&pb, sco_buf, rx_even);
                        /* Match hardware controller's exact CVSD packet size (48/60/64) */
                        if (rx_even >= 16 && rx_even <= (size_t)mtu && rx_even <= MSBC_PCM_BYTES) {
                            cvsd_pkt_len = rx_even;
                        }
                        tx_credit_bytes += rx_even;
                    }
                } else {
                    decode_msbc_rx(&pb, &msbc, sco_buf, (size_t)n);
                    tx_credit_bytes += (size_t)n;
                }
            }

            /* Pace TX 1:1 with RX on the Bluetooth piconet clock */
            size_t step_bytes = use_msbc ? MSBC_PACKET_LEN : cvsd_pkt_len;
            /* Never send more than 2 packets in one wakeup to avoid kernel queue spikes */
            if (tx_credit_bytes > step_bytes * 2U) {
                tx_credit_bytes = step_bytes * 2U;
            }
            while (tx_credit_bytes >= step_bytes && atomic_load(&g_running)) {
                int sret = send_one_sco_packet(
                    sco_fd, &pb, use_msbc, cvsd_pkt_len, &msbc, &tx_pkts, &tx_eagain
                );
                if (sret < 0) {
                    atomic_store(&g_running, false);
                    break;
                }
                if (sret == 0) {
                    /* EAGAIN: kernel queue full, clear remaining credit */
                    tx_credit_bytes = 0;
                    break;
                }
                tx_credit_bytes -= step_bytes;
            }
        } else if (now_ns - last_rx_ns > 30000000ULL) {
            /* Monotonic fallback ONLY if RX has been silent > 30 ms */
            uint64_t pkt_ns = use_msbc
                ? 7500000ULL
                : ((uint64_t)cvsd_pkt_len * 1000000000ULL) / ((uint64_t)rate * 2ULL);
            if (now_ns - last_fallback_tx_ns >= pkt_ns) {
                last_fallback_tx_ns = now_ns;
                if (send_one_sco_packet(
                        sco_fd, &pb, use_msbc, cvsd_pkt_len, &msbc, &tx_pkts, &tx_eagain) < 0) {
                    break;
                }
            }
        }

        if (now_ns - last_stats_ns >= 10000000000ULL) {
            last_stats_ns = now_ns;
            size_t dl_len = 0;
            uint64_t dl_drop = 0;
            uint64_t dl_underrun = 0;
            dl_rb_stats(&pb.dl_rb, &dl_len, &dl_drop, &dl_underrun);
            uint32_t dl_ms = (uint32_t)((dl_len * 1000U) / (rate * 2U));
            int ul_neg = 0;
            uint32_t ul_lat_ms = pa_bridge_get_uplink_latency_ms(&pb, &ul_neg);
            int32_t rx_peak = pb.rx_peak;
            pb.rx_peak = 0;
            fprintf(stderr,
                    "STATS rx_pkts=%llu tx_pkts=%llu pkt_len=%zu tx_eagain=%llu "
                    "dl_ms=%u dl_drop_b=%llu dl_underrun=%llu "
                    "ul_lat_ms=%u ul_neg=%d ul_wr_b=%llu ul_drop_b=%llu rx_peak=%d\n",
                    (unsigned long long)rx_pkts,
                    (unsigned long long)tx_pkts,
                    use_msbc ? (size_t)MSBC_PACKET_LEN : cvsd_pkt_len,
                    (unsigned long long)tx_eagain,
                    dl_ms,
                    (unsigned long long)dl_drop,
                    (unsigned long long)dl_underrun,
                    ul_lat_ms,
                    ul_neg,
                    (unsigned long long)pb.ul_written_bytes,
                    (unsigned long long)pb.ul_dropped_bytes,
                    rx_peak);
            fflush(stderr);
        }
    }

    pa_bridge_cleanup(&pb);
    close(sco_fd);
    if (msbc.ready) {
        sbc_finish(&msbc.sbc_enc);
        sbc_finish(&msbc.sbc_dec);
    }
    return 0;
}
