#include <stddef.h>
#include <stdint.h>

static void decode_chunk(uint8_t *buf, size_t n, uint32_t addr_offset) {
    if (n < 5) {
        return;
    }
    const size_t end = n - 4;
    size_t i = 0;
    while (i < end) {
        const uint8_t op = buf[i];
        if (op == 0xE8 || op == 0xE9) {
            i++;
            const uint8_t b3 = buf[i + 3];
            if (b3 == 0x00 || b3 == 0xFF) {
                const uint32_t addr = (addr_offset + (uint32_t)i + 4u) & 0xFFFFFFu;
                const uint32_t val = (uint32_t)buf[i] |
                                     ((uint32_t)buf[i + 1] << 8) |
                                     ((uint32_t)buf[i + 2] << 16);
                const uint32_t rel = val - addr;
                if (rel & 0x800000u) {
                    buf[i + 3] = b3 ^ 0xFFu;
                }
                buf[i] = (uint8_t)(rel & 0xFFu);
                buf[i + 1] = (uint8_t)((rel >> 8) & 0xFFu);
                buf[i + 2] = (uint8_t)((rel >> 16) & 0xFFu);
            }
            i += 4;
        } else {
            i++;
        }
    }
}

void decode_file_64k(uint8_t *buf, size_t n) {
    size_t pos = 0;
    while (pos < n) {
        const size_t chunk = (n - pos > 65536) ? 65536 : (n - pos);
        decode_chunk(buf + pos, chunk, (uint32_t)pos);
        pos += chunk;
    }
}
