/*
 * wp_rtp_bridge.c - Low-latency G.711 RTP <-> PipeWire/PulseAudio audio bridge
 *
 * Connects a Grandstream HT801 v2 RTP UDP stream (G.711 PCMA / PCMU, 8 kHz,
 * 20 ms frames = 160 samples) to permanent PipeWire virtual devices
 * (whatsapp_handset_sink.monitor and whatsapp_mic_sink) via libpulse async
 * streams (PA_STREAM_ADJUST_LATENCY).
 *
 * Low-latency design:
 *   1. Async libpulse streams with PA_STREAM_ADJUST_LATENCY and bounded
 *      maxlength/tlength/fragsize (sized cleanly for 20 ms RTP frames).
 *   2. Bounded downlink ringbuffer with prime hysteresis (~25 ms) and
 *      high-water trimming (~55 ms) to absorb PipeWire quantum jitter cleanly.
 *   3. Single-threaded poll() UDP I/O loop with strict CLOCK_MONOTONIC 20 ms
 *      RTP TX pacing and RFC 3550 framing.
 *   4. Non-blocking uplink writes capped to pa_stream_writable_size() (keeping
 *      newest samples rather than discarding entire 20 ms frames), so clock
 *      drift never accumulates lag or stalls playback prebuf.
 *   5. Auto-decodes both G.711 PCMU (PT 0) and PCMA (PT 8) on RX, and handles
 *      RFC 4733 DTMF telephone-event packets without audio clicks.
 *
 * Build: make -C native/rtp_bridge
 * Usage: wp-rtp-bridge --bind-ip 0.0.0.0 --local-port 16384 \
 *            --remote-ip 10.77.0.10 --remote-port 5004 \
 *            --codec pcma|pcmu --dtmf-pt 101 \
 *            --sink-monitor whatsapp_handset_sink.monitor \
 *            --source whatsapp_mic_sink
 */

#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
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
#include <time.h>
#include <unistd.h>

#include <pulse/pulseaudio.h>

#define RTP_SAMPLE_RATE 8000U
#define RTP_FRAME_MS 20U
#define RTP_FRAME_SAMPLES 160U
#define RTP_FRAME_PCM_BYTES (RTP_FRAME_SAMPLES * 2U)
#define RTP_HEADER_LEN 12U
#define RTP_PACKET_MAX 1500U
#define RTP_PT_PCMU 0U
#define RTP_PT_PCMA 8U

/* Bounded latency targets (milliseconds), sized for 20 ms (320-byte) RTP frames */
#define PA_CAPTURE_FRAG_MS 10U
#define PA_CAPTURE_MAX_MS 60U
#define PA_PLAYBACK_PREBUF_MS 20U
#define PA_PLAYBACK_TLENGTH_MS 60U
#define PA_PLAYBACK_MINREQ_MS 10U
#define PA_PLAYBACK_MAX_MS 120U

#define DL_PRIME_MS 25U
#define DL_TARGET_MS 25U
#define DL_MAX_MS 55U
#define DL_CAP_MS 100U

/* Max buffer size: 100 ms @ 8 kHz S16LE mono = 1600 bytes (round up to 4096) */
#define DL_RB_STORAGE 4096U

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
    size_t b = ((size_t)rate * 2U * (size_t)ms) / 1000U;
    return b & ~(size_t)1U;
}

/* --- ITU-T G.711 A-law (PCMA) & u-law (PCMU) --- */

static uint8_t linear_to_alaw(int16_t pcm) {
    int sign = (~pcm >> 8) & 0x80;
    int mag = (pcm < 0) ? -pcm : pcm;
    if (mag > 32635) {
        mag = 32635;
    }
    int comp;
    if (mag >= 256) {
        int exp = 7;
        for (int mask = 0x4000; (mag & mask) == 0 && exp > 1; exp--, mask >>= 1) {
        }
        int mant = (mag >> (exp + 3)) & 0x0F;
        comp = (exp << 4) | mant;
    } else {
        comp = mag >> 4;
    }
    return (uint8_t)((comp | sign) ^ 0x55);
}

static int16_t alaw_to_linear(uint8_t alaw) {
    alaw ^= 0x55;
    int t = (alaw & 0x0F) << 4;
    int seg = (alaw & 0x70) >> 4;
    switch (seg) {
        case 0:
            t += 8;
            break;
        case 1:
            t += 0x108;
            break;
        default:
            t += 0x108;
            t <<= (seg - 1);
            break;
    }
    return (int16_t)((alaw & 0x80) ? t : -t);
}

static uint8_t linear_to_ulaw(int16_t pcm) {
    int sign = (pcm < 0) ? 0x80 : 0x00;
    int mag = (pcm < 0) ? -pcm : pcm;
    if (mag > 32635) {
        mag = 32635;
    }
    mag += 0x84;
    int exp = 7;
    for (int mask = 0x4000; (mag & mask) == 0 && exp > 0; exp--, mask >>= 1) {
    }
    int mant = (mag >> (exp + 3)) & 0x0F;
    return (uint8_t)(~(sign | (exp << 4) | mant));
}

static int16_t ulaw_to_linear(uint8_t ulaw) {
    ulaw = (uint8_t)(~ulaw);
    int sign = ulaw & 0x80;
    int exp = (ulaw >> 4) & 0x07;
    int mant = ulaw & 0x0F;
    int t = (((mant << 3) + 0x84) << exp) - 0x84;
    return (int16_t)(sign ? -t : t);
}

/* --- Bounded Downlink Ringbuffer --- */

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
}

static void dl_rb_destroy(dl_ringbuf_t *rb) {
    pthread_mutex_destroy(&rb->lock);
}

static void dl_rb_drop_oldest_locked(dl_ringbuf_t *rb, size_t n) {
    if (n > rb->len) {
        n = rb->len;
    }
    n &= ~(size_t)1U;
    rb->head = (rb->head + n) % rb->cap;
    rb->len -= n;
    rb->dropped_bytes += n;
}

static void dl_rb_push(dl_ringbuf_t *rb, const uint8_t *src, size_t n) {
    if (n == 0) {
        return;
    }
    pthread_mutex_lock(&rb->lock);

    if (n >= rb->cap) {
        size_t keep = rb->target_bytes & ~(size_t)1U;
        if (keep > n) {
            keep = n & ~(size_t)1U;
        }
        src += (n - keep);
        rb->dropped_bytes += (rb->len + (n - keep));
        rb->head = 0;
        rb->tail = 0;
        rb->len = 0;
        n = keep;
    } else if (rb->len + n > rb->cap) {
        dl_rb_drop_oldest_locked(rb, (rb->len + n) - rb->cap);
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

    if (rb->len > rb->max_bytes) {
        dl_rb_drop_oldest_locked(rb, rb->len - rb->target_bytes);
    }
    if (!rb->primed && rb->len >= rb->prime_bytes) {
        rb->primed = true;
    }

    pthread_mutex_unlock(&rb->lock);
}

static bool dl_rb_pop(dl_ringbuf_t *rb, uint8_t *dst, size_t n) {
    pthread_mutex_lock(&rb->lock);
    if (!rb->primed || rb->len < n) {
        rb->primed = false;
        rb->underruns++;
        pthread_mutex_unlock(&rb->lock);
        memset(dst, 0, n);
        return false;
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
    return true;
}

static void dl_rb_stats(dl_ringbuf_t *rb, size_t *out_len, uint64_t *out_drop, uint64_t *out_und) {
    pthread_mutex_lock(&rb->lock);
    *out_len = rb->len;
    *out_drop = rb->dropped_bytes;
    *out_und = rb->underruns;
    pthread_mutex_unlock(&rb->lock);
}

/* --- Async PulseAudio / PipeWire Context --- */

typedef struct {
    pa_threaded_mainloop *ml;
    pa_context *ctx;
    pa_stream *cap_stream;
    pa_stream *play_stream;
    dl_ringbuf_t dl_rb;
    uint32_t sample_rate;
    bool ctx_ready;
    atomic_bool ctx_failed;
    atomic_bool init_done;
    bool cap_ready;
    bool play_ready;
    uint64_t ul_written_bytes;
    uint64_t ul_dropped_bytes;
    int32_t rx_peak;
} pa_bridge_t;

static void *pa_init_timeout_thread(void *arg) {
    pa_bridge_t *b = (pa_bridge_t *)arg;
    /* 10-second bounded startup deadline for PulseAudio context + stream readiness */
    for (int i = 0; i < 100; i++) {
        if (atomic_load(&b->init_done) || !atomic_load(&g_running)) {
            return NULL;
        }
        struct timespec ts = {0, 100000000L}; /* 100 ms */
        nanosleep(&ts, NULL);
    }
    if (!atomic_load(&b->init_done)) {
        fprintf(stderr, "wp-rtp-bridge: timed out waiting for PipeWire/PulseAudio readiness\n");
        fflush(stderr);
        atomic_store(&b->ctx_failed, true);
        if (b->ml) {
            pa_threaded_mainloop_lock(b->ml);
            pa_threaded_mainloop_signal(b->ml, 0);
            pa_threaded_mainloop_unlock(b->ml);
        }
    }
    return NULL;
}

static void pa_ctx_state_cb(pa_context *c, void *userdata) {
    pa_bridge_t *b = (pa_bridge_t *)userdata;
    pa_context_state_t st = pa_context_get_state(c);
    if (st == PA_CONTEXT_READY) {
        b->ctx_ready = true;
        pa_threaded_mainloop_signal(b->ml, 0);
    } else if (st == PA_CONTEXT_FAILED || st == PA_CONTEXT_TERMINATED) {
        atomic_store(&b->ctx_failed, true);
        pa_threaded_mainloop_signal(b->ml, 0);
    }
}

static void pa_cap_state_cb(pa_stream *s, void *userdata) {
    pa_bridge_t *b = (pa_bridge_t *)userdata;
    pa_stream_state_t st = pa_stream_get_state(s);
    if (st == PA_STREAM_READY) {
        b->cap_ready = true;
        pa_threaded_mainloop_signal(b->ml, 0);
    } else if (st == PA_STREAM_FAILED || st == PA_STREAM_TERMINATED) {
        atomic_store(&b->ctx_failed, true);
        pa_threaded_mainloop_signal(b->ml, 0);
    }
}

static void pa_play_state_cb(pa_stream *s, void *userdata) {
    pa_bridge_t *b = (pa_bridge_t *)userdata;
    pa_stream_state_t st = pa_stream_get_state(s);
    if (st == PA_STREAM_READY) {
        b->play_ready = true;
        pa_threaded_mainloop_signal(b->ml, 0);
    } else if (st == PA_STREAM_FAILED || st == PA_STREAM_TERMINATED) {
        atomic_store(&b->ctx_failed, true);
        pa_threaded_mainloop_signal(b->ml, 0);
    }
}

static void pa_cap_read_cb(pa_stream *s, size_t nbytes, void *userdata) {
    (void)nbytes;
    pa_bridge_t *b = (pa_bridge_t *)userdata;
    while (pa_stream_readable_size(s) > 0) {
        const void *data = NULL;
        size_t len = 0;
        if (pa_stream_peek(s, &data, &len) < 0) {
            break;
        }
        if (len == 0) {
            break;
        }
        if (data != NULL) {
            dl_rb_push(&b->dl_rb, (const uint8_t *)data, len);
        }
        pa_stream_drop(s);
    }
}

static void pa_bridge_cleanup(pa_bridge_t *b) {
    if (b->ml) {
        pa_threaded_mainloop_lock(b->ml);
        if (b->cap_stream) {
            pa_stream_set_read_callback(b->cap_stream, NULL, NULL);
            pa_stream_set_state_callback(b->cap_stream, NULL, NULL);
            pa_stream_disconnect(b->cap_stream);
            pa_stream_unref(b->cap_stream);
            b->cap_stream = NULL;
        }
        if (b->play_stream) {
            pa_stream_set_state_callback(b->play_stream, NULL, NULL);
            pa_stream_disconnect(b->play_stream);
            pa_stream_unref(b->play_stream);
            b->play_stream = NULL;
        }
        if (b->ctx) {
            pa_context_set_state_callback(b->ctx, NULL, NULL);
            pa_context_disconnect(b->ctx);
            pa_context_unref(b->ctx);
            b->ctx = NULL;
        }
        pa_threaded_mainloop_unlock(b->ml);
        pa_threaded_mainloop_stop(b->ml);
        pa_threaded_mainloop_free(b->ml);
        b->ml = NULL;
    }
    dl_rb_destroy(&b->dl_rb);
}

static int pa_bridge_init(
    pa_bridge_t *b,
    uint32_t rate,
    const char *sink_monitor,
    const char *mic_sink
) {
    memset(b, 0, sizeof(*b));
    atomic_init(&b->ctx_failed, false);
    atomic_init(&b->init_done, false);
    b->sample_rate = rate;
    dl_rb_init(&b->dl_rb, rate);

    b->ml = pa_threaded_mainloop_new();
    if (!b->ml) {
        fprintf(stderr, "wp-rtp-bridge: pa_threaded_mainloop_new failed\n");
        return -1;
    }
    pa_mainloop_api *api = pa_threaded_mainloop_get_api(b->ml);
    b->ctx = pa_context_new(api, "whatsapp-phone-rtp");
    if (!b->ctx) {
        fprintf(stderr, "wp-rtp-bridge: pa_context_new failed\n");
        pa_bridge_cleanup(b);
        return -1;
    }
    pa_context_set_state_callback(b->ctx, pa_ctx_state_cb, b);

    if (pa_threaded_mainloop_start(b->ml) < 0) {
        fprintf(stderr, "wp-rtp-bridge: pa_threaded_mainloop_start failed\n");
        pa_bridge_cleanup(b);
        return -1;
    }

    pthread_t timeout_tid;
    bool has_timeout_thread = (pthread_create(&timeout_tid, NULL, pa_init_timeout_thread, b) == 0);

    pa_threaded_mainloop_lock(b->ml);
    if (pa_context_connect(b->ctx, NULL, PA_CONTEXT_NOFLAGS, NULL) < 0) {
        fprintf(stderr, "wp-rtp-bridge: pa_context_connect failed: %s\n",
                pa_strerror(pa_context_errno(b->ctx)));
        pa_threaded_mainloop_unlock(b->ml);
        atomic_store(&b->init_done, true);
        if (has_timeout_thread) {
            pthread_join(timeout_tid, NULL);
        }
        pa_bridge_cleanup(b);
        return -1;
    }

    while (!b->ctx_ready && !atomic_load(&b->ctx_failed)) {
        pa_threaded_mainloop_wait(b->ml);
    }
    if (!b->ctx_ready) {
        fprintf(stderr, "wp-rtp-bridge: PulseAudio context failed to connect\n");
        pa_threaded_mainloop_unlock(b->ml);
        atomic_store(&b->init_done, true);
        if (has_timeout_thread) {
            pthread_join(timeout_tid, NULL);
        }
        pa_bridge_cleanup(b);
        return -1;
    }

    pa_sample_spec ss;
    ss.format = PA_SAMPLE_S16LE;
    ss.rate = rate;
    ss.channels = 1;

    b->cap_stream = pa_stream_new(b->ctx, "rtp-downlink-capture", &ss, NULL);
    b->play_stream = pa_stream_new(b->ctx, "rtp-uplink-playback", &ss, NULL);
    if (!b->cap_stream || !b->play_stream) {
        fprintf(stderr, "wp-rtp-bridge: pa_stream_new failed\n");
        pa_threaded_mainloop_unlock(b->ml);
        atomic_store(&b->init_done, true);
        if (has_timeout_thread) {
            pthread_join(timeout_tid, NULL);
        }
        pa_bridge_cleanup(b);
        return -1;
    }

    pa_stream_set_state_callback(b->cap_stream, pa_cap_state_cb, b);
    pa_stream_set_read_callback(b->cap_stream, pa_cap_read_cb, b);
    pa_stream_set_state_callback(b->play_stream, pa_play_state_cb, b);

    pa_buffer_attr cap_attr;
    cap_attr.maxlength = (uint32_t)ms_to_bytes(rate, PA_CAPTURE_MAX_MS);
    cap_attr.fragsize = (uint32_t)ms_to_bytes(rate, PA_CAPTURE_FRAG_MS);
    cap_attr.tlength = (uint32_t)-1;
    cap_attr.prebuf = (uint32_t)-1;
    cap_attr.minreq = (uint32_t)-1;

    pa_buffer_attr play_attr;
    play_attr.maxlength = (uint32_t)ms_to_bytes(rate, PA_PLAYBACK_MAX_MS);
    play_attr.tlength = (uint32_t)ms_to_bytes(rate, PA_PLAYBACK_TLENGTH_MS);
    play_attr.prebuf = (uint32_t)ms_to_bytes(rate, PA_PLAYBACK_PREBUF_MS);
    play_attr.minreq = (uint32_t)ms_to_bytes(rate, PA_PLAYBACK_MINREQ_MS);
    play_attr.fragsize = (uint32_t)-1;

    pa_stream_flags_t flags = (pa_stream_flags_t)(
        PA_STREAM_ADJUST_LATENCY | PA_STREAM_INTERPOLATE_TIMING | PA_STREAM_AUTO_TIMING_UPDATE
    );

    if (pa_stream_connect_record(b->cap_stream, sink_monitor, &cap_attr, flags) < 0) {
        fprintf(stderr, "wp-rtp-bridge: pa_stream_connect_record(%s) failed: %s\n",
                sink_monitor, pa_strerror(pa_context_errno(b->ctx)));
        pa_threaded_mainloop_unlock(b->ml);
        atomic_store(&b->init_done, true);
        if (has_timeout_thread) {
            pthread_join(timeout_tid, NULL);
        }
        pa_bridge_cleanup(b);
        return -1;
    }

    if (pa_stream_connect_playback(b->play_stream, mic_sink, &play_attr, flags, NULL, NULL) < 0) {
        fprintf(stderr, "wp-rtp-bridge: pa_stream_connect_playback(%s) failed: %s\n",
                mic_sink, pa_strerror(pa_context_errno(b->ctx)));
        pa_threaded_mainloop_unlock(b->ml);
        atomic_store(&b->init_done, true);
        if (has_timeout_thread) {
            pthread_join(timeout_tid, NULL);
        }
        pa_bridge_cleanup(b);
        return -1;
    }

    while ((!b->cap_ready || !b->play_ready) && !atomic_load(&b->ctx_failed)) {
        pa_threaded_mainloop_wait(b->ml);
    }

    bool ok = b->cap_ready && b->play_ready && !atomic_load(&b->ctx_failed);
    if (ok) {
        const pa_buffer_attr *eff_cap = pa_stream_get_buffer_attr(b->cap_stream);
        const pa_buffer_attr *eff_play = pa_stream_get_buffer_attr(b->play_stream);
        if (eff_cap && eff_play) {
            fprintf(
                stderr,
                "INFO PA streams ready rate=%u cap(frag=%u,max=%u) "
                "play(tlen=%u,prebuf=%u,minreq=%u,max=%u)\n",
                rate,
                eff_cap->fragsize,
                eff_cap->maxlength,
                eff_play->tlength,
                eff_play->prebuf,
                eff_play->minreq,
                eff_play->maxlength
            );
            fflush(stderr);
        }
    }
    pa_threaded_mainloop_unlock(b->ml);
    atomic_store(&b->init_done, true);
    if (has_timeout_thread) {
        pthread_join(timeout_tid, NULL);
    }
    if (!ok) {
        fprintf(stderr, "wp-rtp-bridge: PulseAudio streams failed to become ready\n");
        pa_bridge_cleanup(b);
        return -1;
    }
    return 0;
}

static void pa_bridge_write_uplink(pa_bridge_t *b, const int16_t *pcm, size_t nbytes) {
    if (!b->ml || !b->play_stream || nbytes == 0) {
        return;
    }

    size_t nsamples = nbytes / sizeof(int16_t);
    for (size_t i = 0; i < nsamples; i++) {
        int32_t a = (pcm[i] < 0) ? -(int32_t)pcm[i] : (int32_t)pcm[i];
        if (a > b->rx_peak) {
            b->rx_peak = a;
        }
    }

    pa_threaded_mainloop_lock(b->ml);
    if (pa_stream_get_state(b->play_stream) != PA_STREAM_READY) {
        pa_threaded_mainloop_unlock(b->ml);
        return;
    }

    size_t writable = pa_stream_writable_size(b->play_stream);
    if (writable == (size_t)-1) {
        pa_threaded_mainloop_unlock(b->ml);
        return;
    }

    const uint8_t *src = (const uint8_t *)pcm;
    size_t to_write = nbytes;
    if (writable < to_write) {
        size_t aligned_w = writable & ~(size_t)1U;
        b->ul_dropped_bytes += (to_write - aligned_w);
        if (aligned_w > 0) {
            /* Keep newest portion of the frame instead of discarding the entire packet */
            src += (to_write - aligned_w);
        }
        to_write = aligned_w;
    }

    if (to_write > 0) {
        if (pa_stream_write(b->play_stream, src, to_write, NULL, 0, PA_SEEK_RELATIVE) < 0) {
            fprintf(stderr, "ERROR pa_stream_write: %s\n",
                    pa_strerror(pa_context_errno(b->ctx)));
            atomic_store(&b->ctx_failed, true);
        } else {
            b->ul_written_bytes += to_write;
        }
    }
    pa_threaded_mainloop_unlock(b->ml);
}

/* --- RFC 4733 DTMF Helper --- */

static char dtmf_event_to_char(uint8_t ev) {
    if (ev <= 9) {
        return (char)('0' + ev);
    }
    if (ev == 10) {
        return '*';
    }
    if (ev == 11) {
        return '#';
    }
    if (ev <= 15) {
        return (char)('A' + (ev - 12));
    }
    return '\0';
}

/* --- Main RTP Loop --- */

static void usage(const char *prog) {
    fprintf(
        stderr,
        "Usage: %s --bind-ip IP --local-port PORT --remote-ip IP --remote-port PORT "
        "[--codec pcma|pcmu] [--dtmf-pt 101] [--sink-monitor NAME] [--source NAME]\n",
        prog
    );
}

int main(int argc, char **argv) {
    const char *bind_ip = "0.0.0.0";
    const char *remote_ip = NULL;
    const char *codec_str = "pcma";
    const char *sink_monitor = "whatsapp_handset_sink.monitor";
    const char *mic_sink = "whatsapp_mic_sink";
    int local_port = 0;
    int remote_port = 0;
    int dtmf_pt = 101;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--self-test") == 0) {
            printf("wp-rtp-bridge ok\n");
            return 0;
        } else if (strcmp(argv[i], "--bind-ip") == 0 && i + 1 < argc) {
            bind_ip = argv[++i];
        } else if (strcmp(argv[i], "--local-port") == 0 && i + 1 < argc) {
            local_port = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--remote-ip") == 0 && i + 1 < argc) {
            remote_ip = argv[++i];
        } else if (strcmp(argv[i], "--remote-port") == 0 && i + 1 < argc) {
            remote_port = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--codec") == 0 && i + 1 < argc) {
            codec_str = argv[++i];
        } else if (strcmp(argv[i], "--dtmf-pt") == 0 && i + 1 < argc) {
            dtmf_pt = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--sink-monitor") == 0 && i + 1 < argc) {
            sink_monitor = argv[++i];
        } else if (strcmp(argv[i], "--source") == 0 && i + 1 < argc) {
            mic_sink = argv[++i];
        } else {
            usage(argv[0]);
            return 2;
        }
    }

    if (!remote_ip || local_port <= 0 || remote_port <= 0) {
        usage(argv[0]);
        return 2;
    }

    bool use_ulaw = (strcmp(codec_str, "pcmu") == 0 || strcmp(codec_str, "ulaw") == 0);
    uint8_t audio_pt = use_ulaw ? RTP_PT_PCMU : RTP_PT_PCMA;

    signal(SIGINT, handle_signal);
    signal(SIGTERM, handle_signal);
    signal(SIGPIPE, SIG_IGN);

    int sock = socket(AF_INET, SOCK_DGRAM, 0);
    if (sock < 0) {
        perror("wp-rtp-bridge: socket");
        return 1;
    }

    int reuse = 1;
    (void)setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    int rcvbuf = 65536;
    int sndbuf = 65536;
    (void)setsockopt(sock, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));
    (void)setsockopt(sock, SOL_SOCKET, SO_SNDBUF, &sndbuf, sizeof(sndbuf));

    int flags = fcntl(sock, F_GETFL, 0);
    if (flags >= 0) {
        (void)fcntl(sock, F_SETFL, flags | O_NONBLOCK);
    }

    struct sockaddr_in local_addr;
    memset(&local_addr, 0, sizeof(local_addr));
    local_addr.sin_family = AF_INET;
    local_addr.sin_port = htons((uint16_t)local_port);
    if (inet_pton(AF_INET, bind_ip, &local_addr.sin_addr) != 1) {
        local_addr.sin_addr.s_addr = INADDR_ANY;
    }
    if (bind(sock, (struct sockaddr *)&local_addr, sizeof(local_addr)) < 0) {
        perror("wp-rtp-bridge: bind");
        close(sock);
        return 1;
    }

    struct sockaddr_in remote_addr;
    memset(&remote_addr, 0, sizeof(remote_addr));
    remote_addr.sin_family = AF_INET;
    remote_addr.sin_port = htons((uint16_t)remote_port);
    if (inet_pton(AF_INET, remote_ip, &remote_addr.sin_addr) != 1) {
        fprintf(stderr, "wp-rtp-bridge: invalid remote IP %s\n", remote_ip);
        close(sock);
        return 1;
    }

    pa_bridge_t pa;
    if (pa_bridge_init(&pa, RTP_SAMPLE_RATE, sink_monitor, mic_sink) != 0) {
        close(sock);
        return 1;
    }

    fprintf(
        stderr,
        "INFO active codec=%s(pt=%u) local=%s:%d remote=%s:%d\n",
        use_ulaw ? "PCMU" : "PCMA",
        (unsigned)audio_pt,
        bind_ip,
        local_port,
        remote_ip,
        remote_port
    );
    fflush(stderr);

    uint16_t tx_seq = (uint16_t)(monotonic_ns() & 0xFFFFU);
    uint32_t tx_ts = (uint32_t)(monotonic_ns() & 0xFFFFFFFFU);
    uint32_t tx_ssrc = (uint32_t)((monotonic_ns() ^ ((uint64_t)getpid() << 16)) & 0xFFFFFFFFU);
    bool first_tx = true;
    bool logged_first_rx = false;

    bool has_last_dtmf_ts = false;
    uint32_t last_dtmf_ts = 0;

    uint64_t rx_pkts = 0;
    uint64_t rx_ignored_pt = 0;
    uint64_t rx_ignored_peer = 0;
    uint64_t tx_pkts = 0;
    uint64_t tx_err = 0;
    int last_rx_pt = -1;

    uint64_t frame_interval_ns = (uint64_t)RTP_FRAME_MS * 1000000ULL;
    uint64_t start_ns = monotonic_ns();
    uint64_t next_tx_ns = start_ns + frame_interval_ns;
    /* Emit first STATS after 3s, then every 5s */
    uint64_t last_stats_ns = (start_ns > 2000000000ULL) ? (start_ns - 2000000000ULL) : 0ULL;

    uint8_t rx_buf[RTP_PACKET_MAX];
    int16_t rx_pcm[RTP_PACKET_MAX];
    int16_t tx_pcm[RTP_FRAME_SAMPLES];
    uint8_t tx_pkt[RTP_HEADER_LEN + RTP_FRAME_SAMPLES];

    while (atomic_load(&g_running) && !atomic_load(&pa.ctx_failed)) {
        uint64_t now = monotonic_ns();
        int timeout_ms = 1;
        if (next_tx_ns > now) {
            uint64_t delta_ms = (next_tx_ns - now + 999999ULL) / 1000000ULL;
            if (delta_ms > 20) {
                delta_ms = 20;
            }
            timeout_ms = (int)delta_ms;
        } else {
            timeout_ms = 0;
        }

        struct pollfd pfd;
        pfd.fd = sock;
        pfd.events = POLLIN;
        pfd.revents = 0;

        int pr = poll(&pfd, 1, timeout_ms);
        if (pr > 0 && (pfd.revents & POLLIN)) {
            for (;;) {
                struct sockaddr_in peer_addr;
                socklen_t peer_len = sizeof(peer_addr);
                ssize_t n = recvfrom(
                    sock,
                    rx_buf,
                    sizeof(rx_buf),
                    0,
                    (struct sockaddr *)&peer_addr,
                    &peer_len
                );
                if (n < 0) {
                    if (errno == EAGAIN || errno == EWOULDBLOCK) {
                        break;
                    }
                    break;
                }
                /* Enforce negotiated ATA peer IP to block stray/spoofed LAN UDP packets */
                if (peer_addr.sin_addr.s_addr != remote_addr.sin_addr.s_addr) {
                    rx_ignored_peer++;
                    continue;
                }
                if (n < (ssize_t)RTP_HEADER_LEN) {
                    continue;
                }
                if ((rx_buf[0] & 0xC0U) != 0x80U) {
                    continue; /* Not RTP v2 */
                }
                size_t total_len = (size_t)n;
                size_t hdr_len = RTP_HEADER_LEN + (size_t)(rx_buf[0] & 0x0FU) * 4U;
                if (hdr_len >= total_len) {
                    continue;
                }
                if (rx_buf[0] & 0x10U) {
                    if (total_len - hdr_len < 4U) {
                        continue;
                    }
                    uint16_t ext_words = (uint16_t)((rx_buf[hdr_len + 2] << 8) | rx_buf[hdr_len + 3]);
                    size_t ext_bytes = 4U + (size_t)ext_words * 4U;
                    if (ext_bytes >= total_len - hdr_len) {
                        continue;
                    }
                    hdr_len += ext_bytes;
                }
                if (rx_buf[0] & 0x20U) {
                    uint8_t pad = rx_buf[total_len - 1];
                    if (pad == 0 || (size_t)pad >= total_len - hdr_len) {
                        continue;
                    }
                    total_len -= pad;
                }
                if (total_len <= hdr_len) {
                    continue;
                }

                uint8_t pt = rx_buf[1] & 0x7FU;
                const uint8_t *payload = rx_buf + hdr_len;
                size_t payload_len = total_len - hdr_len;

                if ((int)pt == dtmf_pt && payload_len >= 4U) {
                    uint8_t ev = payload[0];
                    bool end_bit = (payload[1] & 0x80U) != 0;
                    uint32_t rtp_ts = ((uint32_t)rx_buf[4] << 24)
                                      | ((uint32_t)rx_buf[5] << 16)
                                      | ((uint32_t)rx_buf[6] << 8)
                                      | (uint32_t)rx_buf[7];
                    if (end_bit && (!has_last_dtmf_ts || rtp_ts != last_dtmf_ts)) {
                        has_last_dtmf_ts = true;
                        last_dtmf_ts = rtp_ts;
                        char ch = dtmf_event_to_char(ev);
                        if (ch != '\0') {
                            printf("DTMF:%c\n", ch);
                            fflush(stdout);
                        }
                    }
                    continue;
                }

                if (pt != RTP_PT_PCMU && pt != RTP_PT_PCMA) {
                    rx_ignored_pt++;
                    continue;
                }
                if (payload_len > RTP_PACKET_MAX) {
                    payload_len = RTP_PACKET_MAX;
                }

                if (!logged_first_rx) {
                    char peer_ip[INET_ADDRSTRLEN] = {0};
                    (void)inet_ntop(AF_INET, &peer_addr.sin_addr, peer_ip, sizeof(peer_ip));
                    fprintf(
                        stderr,
                        "INFO first RTP RX from %s:%u pt=%u len=%zu\n",
                        peer_ip,
                        (unsigned)ntohs(peer_addr.sin_port),
                        (unsigned)pt,
                        payload_len
                    );
                    fflush(stderr);
                    logged_first_rx = true;
                }

                rx_pkts++;
                last_rx_pt = (int)pt;

                if (pt == RTP_PT_PCMU) {
                    for (size_t i = 0; i < payload_len; i++) {
                        rx_pcm[i] = ulaw_to_linear(payload[i]);
                    }
                } else {
                    for (size_t i = 0; i < payload_len; i++) {
                        rx_pcm[i] = alaw_to_linear(payload[i]);
                    }
                }
                pa_bridge_write_uplink(&pa, rx_pcm, payload_len * sizeof(int16_t));
            }
        }

        now = monotonic_ns();
        int sent_this_iter = 0;
        while (now >= next_tx_ns && sent_this_iter < 2) {
            (void)dl_rb_pop(&pa.dl_rb, (uint8_t *)tx_pcm, RTP_FRAME_PCM_BYTES);

            tx_pkt[0] = 0x80U;
            tx_pkt[1] = (uint8_t)((first_tx ? 0x80U : 0x00U) | (audio_pt & 0x7FU));
            tx_pkt[2] = (uint8_t)((tx_seq >> 8) & 0xFFU);
            tx_pkt[3] = (uint8_t)(tx_seq & 0xFFU);
            tx_pkt[4] = (uint8_t)((tx_ts >> 24) & 0xFFU);
            tx_pkt[5] = (uint8_t)((tx_ts >> 16) & 0xFFU);
            tx_pkt[6] = (uint8_t)((tx_ts >> 8) & 0xFFU);
            tx_pkt[7] = (uint8_t)(tx_ts & 0xFFU);
            tx_pkt[8] = (uint8_t)((tx_ssrc >> 24) & 0xFFU);
            tx_pkt[9] = (uint8_t)((tx_ssrc >> 16) & 0xFFU);
            tx_pkt[10] = (uint8_t)((tx_ssrc >> 8) & 0xFFU);
            tx_pkt[11] = (uint8_t)(tx_ssrc & 0xFFU);

            if (use_ulaw) {
                for (size_t i = 0; i < RTP_FRAME_SAMPLES; i++) {
                    tx_pkt[RTP_HEADER_LEN + i] = linear_to_ulaw(tx_pcm[i]);
                }
            } else {
                for (size_t i = 0; i < RTP_FRAME_SAMPLES; i++) {
                    tx_pkt[RTP_HEADER_LEN + i] = linear_to_alaw(tx_pcm[i]);
                }
            }

            ssize_t sent = sendto(
                sock,
                tx_pkt,
                sizeof(tx_pkt),
                0,
                (struct sockaddr *)&remote_addr,
                sizeof(remote_addr)
            );

            first_tx = false;
            if (sent >= 0) {
                tx_pkts++;
            } else {
                tx_err++;
            }
            tx_seq++;
            tx_ts += RTP_FRAME_SAMPLES;
            next_tx_ns += frame_interval_ns;
            sent_this_iter++;

            if (now > next_tx_ns + (4ULL * frame_interval_ns)) {
                /* Resync clock if scheduler stalled */
                next_tx_ns = now + frame_interval_ns;
                break;
            }
        }

        if (now >= last_stats_ns + 5000000000ULL) {
            last_stats_ns = now;
            size_t dl_len = 0;
            uint64_t dl_drop = 0;
            uint64_t dl_und = 0;
            dl_rb_stats(&pa.dl_rb, &dl_len, &dl_drop, &dl_und);
            uint32_t dl_ms = (uint32_t)((dl_len * 1000U) / (RTP_SAMPLE_RATE * 2U));
            int32_t rx_peak = pa.rx_peak;
            pa.rx_peak = 0;
            fprintf(
                stderr,
                "STATS rx_pkts=%llu rx_pt=%d rx_ign=%llu rx_peer_ign=%llu rx_peak=%d "
                "tx_pkts=%llu tx_err=%llu dl_ms=%u dl_drop_b=%llu dl_und=%llu "
                "ul_wr_b=%llu ul_drop_b=%llu\n",
                (unsigned long long)rx_pkts,
                last_rx_pt,
                (unsigned long long)rx_ignored_pt,
                (unsigned long long)rx_ignored_peer,
                rx_peak,
                (unsigned long long)tx_pkts,
                (unsigned long long)tx_err,
                dl_ms,
                (unsigned long long)dl_drop,
                (unsigned long long)dl_und,
                (unsigned long long)pa.ul_written_bytes,
                (unsigned long long)pa.ul_dropped_bytes
            );
            fflush(stderr);
        }
    }

    pa_bridge_cleanup(&pa);
    close(sock);
    return 0;
}
