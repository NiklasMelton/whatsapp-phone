CC ?= gcc
CFLAGS ?= -O2 -Wall -Wextra -std=c11 -pthread
LDFLAGS ?= -pthread -lbluetooth -lpulse-simple -lpulse -lsbc

TARGET := wp-sco-bridge

all: $(TARGET)

$(TARGET): wp_sco_bridge.c
	$(CC) $(CFLAGS) -o $@ $< $(LDFLAGS)

clean:
	rm -f $(TARGET) *.o

.PHONY: all clean
