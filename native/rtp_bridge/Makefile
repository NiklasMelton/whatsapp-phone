CC ?= gcc
CFLAGS ?= -O2 -Wall -Wextra -std=gnu11
PKG_CFLAGS := $(shell pkg-config --cflags libpulse 2>/dev/null)
PKG_LIBS := $(shell pkg-config --libs libpulse 2>/dev/null || echo "-lpulse")
LDFLAGS += $(PKG_LIBS) -lpthread -lm

TARGET = wp-rtp-bridge

.PHONY: all clean

all: $(TARGET)

$(TARGET): wp_rtp_bridge.c
	$(CC) $(CFLAGS) $(PKG_CFLAGS) -o $@ $< $(LDFLAGS)

clean:
	rm -f $(TARGET)
