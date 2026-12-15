SWIFTC = swiftc
CACHE_DIR = /tmp/swift-cache
SOURCES = Sources/AudioManager.swift Sources/BluetoothManager.swift Sources/SpeedDial.swift Sources/WhatsAppController.swift Sources/Main.swift
TARGET = wa-phone

.PHONY: all clean

all: $(TARGET)

$(TARGET): $(SOURCES)
	@mkdir -p $(CACHE_DIR)
	$(SWIFTC) -O -module-cache-path $(CACHE_DIR) $(SOURCES) -framework Cocoa -framework ApplicationServices -framework CoreAudio -framework Contacts -framework IOBluetooth -o $(TARGET)

clean:
	rm -f $(TARGET)
