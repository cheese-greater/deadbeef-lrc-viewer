CFLAGS ?= -O2 -Wall -Wextra -Wno-unused-parameter -Wno-deprecated-declarations
PLUGIN = lrc_viewer_gtk3.so
INSTALL_DIRECTORY = $(HOME)/.local/lib/deadbeef

$(PLUGIN): lrc_viewer.c
	$(CC) $(CFLAGS) -std=gnu11 -fPIC -shared -o $@ $< $(shell pkg-config --cflags --libs gtk+-3.0)

install: $(PLUGIN)
	mkdir -p $(INSTALL_DIRECTORY)
	install -m 644 $(PLUGIN) $(INSTALL_DIRECTORY)/

clean:
	rm -f $(PLUGIN)

.PHONY: install clean
