/*
 * wp_sco_bridge.c - Real-time Bluetooth SCO <-> PipeWire/PulseAudio bridge
 *
 * Connects a Bluetooth HFP SCO socket (CVSD 8 kHz or mSBC 16 kHz wideband)
 * to permanent PipeWire virtual devices (whatsapp_handset_sink.monitor and
 * whatsapp_handset_source) via libpulse-simple (pipewire-pulse) + libsbc.
 *
 * Build: make -C native/sco_bridge
 * Usage: wp-sco-bridge --bdaddr AA:BB:CC:DD:EE:FF --codec cvsd|msbc \
 *            --sink-monitor whatsapp_handset_sink.monitor \
 *            --source whatsapp_handset_source
 */

#define _GNU_SOURCE
#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#include <bluetooth/bluetooth.h>
#include <bluetooth/sco.h>
#include <pulse/error.h>
#include <pulse/simple.h>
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

static atomic_bool g_running = true;

static void handle_signal(int sig) {
    (void)sig;
    atomic_store(&g_running, false);
}

typedef struct {
    int sco_fd;
    int mtu;
    bool use_msbc;
    pa_simple *pa_capture;  /* Reads from whatsapp_handset_sink.monitor -> sends to SCO */
    pa_simple *pa_playback; /* Reads from SCO -> writes to whatsapp_handset_source */
} bridge_ctx_t;

static const uint8_t MSBC_H2_SEQ[4] = {0x08, 0x38, 0xC8, 0xF8};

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

    /* Tighter I/O timeout during live streaming so shutdown is prompt */
    struct timeval live_tv = {.tv_sec = 0, .tv_usec = 200000};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &live_tv, sizeof(live_tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &live_tv, sizeof(live_tv));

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

static void *rx_thread_fn(void *arg) {
    /* SCO (handset mic) -> PipeWire virtual mic source (to Chromium WebRTC) */
    bridge_ctx_t *ctx = (bridge_ctx_t *)arg;
    sbc_t sbc_dec;
    bool sbc_ready = false;

    if (ctx->use_msbc) {
        if (sbc_init_msbc(&sbc_dec, 0) == 0) {
            sbc_ready = true;
        } else {
            fprintf(stderr, "ERROR sbc_init_msbc(dec) failed\n");
            atomic_store(&g_running, false);
            return NULL;
        }
    }

    uint8_t sco_buf[256];
    uint8_t pcm_buf[MSBC_PCM_BYTES];
    int pa_err = 0;

    while (atomic_load(&g_running)) {
        ssize_t n = recv(ctx->sco_fd, sco_buf, sizeof(sco_buf), 0);
        if (n < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) {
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

        if (!ctx->use_msbc) {
            if (pa_simple_write(ctx->pa_playback, sco_buf, (size_t)n, &pa_err) < 0) {
                fprintf(stderr, "ERROR pa_simple_write: %s\n", pa_strerror(pa_err));
                atomic_store(&g_running, false);
                break;
            }
        } else {
            size_t decoded = 0;
            bool ok = false;
            if (n >= 2 + MSBC_FRAME_LEN && sco_buf[0] == 0x01) {
                ssize_t consumed = sbc_decode(
                    &sbc_dec,
                    sco_buf + 2,
                    MSBC_FRAME_LEN,
                    pcm_buf,
                    sizeof(pcm_buf),
                    &decoded
                );
                ok = (consumed > 0 && decoded > 0);
            }
            if (!ok) {
                /* Basic packet-loss concealment: emit 7.5 ms of silence */
                memset(pcm_buf, 0, sizeof(pcm_buf));
                decoded = sizeof(pcm_buf);
            }
            if (pa_simple_write(ctx->pa_playback, pcm_buf, decoded, &pa_err) < 0) {
                fprintf(stderr, "ERROR pa_simple_write(msbc): %s\n", pa_strerror(pa_err));
                atomic_store(&g_running, false);
                break;
            }
        }
    }

    if (sbc_ready) {
        sbc_finish(&sbc_dec);
    }
    return NULL;
}

static void *tx_thread_fn(void *arg) {
    /* PipeWire virtual speaker monitor (from Chromium/WAV) -> SCO (handset ear) */
    bridge_ctx_t *ctx = (bridge_ctx_t *)arg;
    sbc_t sbc_enc;
    bool sbc_ready = false;

    if (ctx->use_msbc) {
        if (sbc_init_msbc(&sbc_enc, 0) == 0) {
            sbc_ready = true;
        } else {
            fprintf(stderr, "ERROR sbc_init_msbc(enc) failed\n");
            atomic_store(&g_running, false);
            return NULL;
        }
    }

    const size_t cvsd_chunk = (ctx->mtu > 0 && ctx->mtu <= 120) ? (size_t)ctx->mtu : 48;
    uint8_t pcm_buf[MSBC_PCM_BYTES];
    uint8_t pkt_buf[MSBC_PACKET_LEN];
    uint8_t seq_idx = 0;
    int pa_err = 0;

    while (atomic_load(&g_running)) {
        size_t read_len = ctx->use_msbc ? MSBC_PCM_BYTES : cvsd_chunk;
        if (pa_simple_read(ctx->pa_capture, pcm_buf, read_len, &pa_err) < 0) {
            fprintf(stderr, "ERROR pa_simple_read: %s\n", pa_strerror(pa_err));
            atomic_store(&g_running, false);
            break;
        }

        if (!ctx->use_msbc) {
            ssize_t sent = send(ctx->sco_fd, pcm_buf, read_len, 0);
            if (sent < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
                fprintf(stderr, "INFO SCO send ended: %s\n", strerror(errno));
                atomic_store(&g_running, false);
                break;
            }
        } else {
            ssize_t encoded = 0;
            pkt_buf[0] = 0x01;
            pkt_buf[1] = MSBC_H2_SEQ[seq_idx & 0x03];
            seq_idx++;
            ssize_t consumed = sbc_encode(
                &sbc_enc,
                pcm_buf,
                MSBC_PCM_BYTES,
                pkt_buf + 2,
                MSBC_FRAME_LEN,
                &encoded
            );
            pkt_buf[MSBC_PACKET_LEN - 1] = 0x00;
            if (consumed > 0 && encoded == MSBC_FRAME_LEN) {
                ssize_t sent = send(ctx->sco_fd, pkt_buf, MSBC_PACKET_LEN, 0);
                if (sent < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
                    fprintf(stderr, "INFO SCO send(msbc) ended: %s\n", strerror(errno));
                    atomic_store(&g_running, false);
                    break;
                }
            }
        }
    }

    if (sbc_ready) {
        sbc_finish(&sbc_enc);
    }
    return NULL;
}

int main(int argc, char **argv) {
    const char *bdaddr = NULL;
    const char *codec = "cvsd";
    const char *sink_monitor = "whatsapp_handset_sink.monitor";
    const char *source_name = "whatsapp_handset_source";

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
    int mtu = 0;
    int sco_fd = connect_sco(bdaddr, use_msbc, &mtu);
    if (sco_fd < 0) {
        return 1;
    }

    pa_sample_spec ss = {
        .format = PA_SAMPLE_S16LE,
        .rate = use_msbc ? 16000 : 8000,
        .channels = 1,
    };

    pa_buffer_attr ba = {
        .maxlength = (uint32_t)-1,
        .tlength = (uint32_t)(ss.rate * 2 / 50), /* ~20 ms target buffer */
        .prebuf = (uint32_t)-1,
        .minreq = (uint32_t)-1,
        .fragsize = (uint32_t)(ss.rate * 2 / 100), /* ~10 ms capture fragments */
    };

    int pa_err = 0;
    pa_simple *pa_capture = pa_simple_new(
        NULL, "whatsapp-phone", PA_STREAM_RECORD, sink_monitor, "SCO Downlink",
        &ss, NULL, &ba, &pa_err
    );
    if (!pa_capture) {
        fprintf(stderr, "ERROR pa_simple_new(capture %s): %s\n", sink_monitor, pa_strerror(pa_err));
        close(sco_fd);
        return 1;
    }

    pa_simple *pa_playback = pa_simple_new(
        NULL, "whatsapp-phone", PA_STREAM_PLAYBACK, source_name, "SCO Uplink",
        &ss, NULL, &ba, &pa_err
    );
    if (!pa_playback) {
        fprintf(stderr, "ERROR pa_simple_new(playback %s): %s\n", source_name, pa_strerror(pa_err));
        pa_simple_free(pa_capture);
        close(sco_fd);
        return 1;
    }

    /* Signal Python supervisor that SCO audio is live */
    printf("READY codec=%s mtu=%d\n", use_msbc ? "msbc" : "cvsd", mtu);
    fflush(stdout);

    bridge_ctx_t ctx = {
        .sco_fd = sco_fd,
        .mtu = mtu,
        .use_msbc = use_msbc,
        .pa_capture = pa_capture,
        .pa_playback = pa_playback,
    };

    pthread_t rx_tid, tx_tid;
    pthread_create(&rx_tid, NULL, rx_thread_fn, &ctx);
    pthread_create(&tx_tid, NULL, tx_thread_fn, &ctx);

    pthread_join(rx_tid, NULL);
    atomic_store(&g_running, false);
    pthread_join(tx_tid, NULL);

    pa_simple_free(pa_playback);
    pa_simple_free(pa_capture);
    close(sco_fd);
    return 0;
}
