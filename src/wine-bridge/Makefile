CC      := x86_64-w64-mingw32-gcc
CFLAGS  := -O2 -Wall -Wextra -std=c11
LDFLAGS := -luser32 -ladvapi32
OUT     := ../../build/doubao-wine-bridge.exe
SRC     := doubao_wine_bridge.c

.PHONY: all clean

all: $(OUT)

$(OUT): $(SRC)
	@mkdir -p $(dir $(OUT))
	$(CC) $(CFLAGS) -o $@ $< $(LDFLAGS)

clean:
	rm -f $(OUT)
