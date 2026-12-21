// Execute a NextSync dot binary with a simulated ESP UART and esxDOS.
// stdin/stdout share a socket to the real Python server. One test file per run.
#include <z80ex/z80ex.h>
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef Z80EX_BYTE byte;
typedef Z80EX_WORD word;
static byte mem[65536], rx[8192], regs[256], selected;
static char tx[512];
static const unsigned clocks[] = {28000000, 28571429, 29464286, 30000000,
                                  31000000, 32000000, 33000000, 27000000};
static unsigned head, tail, used, want, rate = 115200, ticks, clock_hz, divisor;
static unsigned link_rate, link_divisor;
static uint64_t cycles, arrival, last_request, max_gap, tx_done;
static FILE *file;
static const char *path, *fault;
static int writes, requests, gets_sent, opens, lost;
static unsigned connects;
static unsigned peak;
#define get(r) z80ex_get_reg(cpu, reg##r)
#define set(r, v) z80ex_set_reg(cpu, reg##r, (v))

static byte read_mem(Z80EX_CONTEXT *cpu, word addr, int fetch, void *ctx) {
    return mem[addr];
}
static void write_mem(Z80EX_CONTEXT *cpu, word addr, byte val, void *ctx) {
    mem[addr] = val;
}
static byte read_port(Z80EX_CONTEXT *cpu, word port, void *ctx) {
    if (port == 0x253b) return regs[selected];
    if (port == 0x133b) {
        byte status = cycles >= tx_done ? 16 : (tx_done - cycles >= 640 * divisor ? 2 : 0);
        // The hardware clears these flags on the first status read.
        if (!strcmp(fault, "uart") && gets_sent == 3 && !lost) {
            status |= 4;
            lost = 1;
        }
        if (head == tail || cycles < arrival) return status;
        if (gets_sent == 3 && lost == 1 && head > 100 && !strcmp(fault, "uart")) {
            status |= 64;
            lost = 2;
        }
        unsigned available = (cycles - arrival) / ticks + 1;
        if (available > tail - head) available = tail - head;
        if (available > peak) peak = available;
        assert(available <= 512);
        return status | 1;
    }
    if (port == 0x143b) {
        assert(head < tail && cycles >= arrival);
        arrival += ticks;
        return rx[head++];
    }
    return 0;
}

static void queue(const void *src, unsigned len) {
    if (head == tail) {
        head = tail = 0;
        arrival = (cycles > tx_done ? cycles : tx_done) + ticks;
    }
    assert(tail + len <= sizeof rx);
    memcpy(rx + tail, src, len);
    tail += len;
}
static void text(const char *s) { queue(s, strlen(s)); }
static void ipd(const byte *data, unsigned len) {
    char header[24];
    snprintf(header, sizeof header, "\r\n+IPD,%u:", len);
    text(header);
    queue(data, len);
}
static void read_exact(byte *buf, unsigned n) {
    while (n) {
        ssize_t got = read(0, buf, n);
        if (got <= 0) exit(3);
        n -= got;
        buf += got;
    }
}

static void exchange(void) {
    byte packet[2048];
    if (last_request && cycles - last_request > max_gap) max_gap = cycles - last_request;
    last_request = cycles;
    link_rate = rate;
    link_divisor = divisor;
    if (++requests > 20000) exit(4);
    if (!lost && ((!strcmp(fault, "lost-next") && !strcmp(tx, "Next")) ||
                  (!strcmp(fault, "lost-first") && !strcmp(tx, "Get")) ||
                  (!strcmp(fault, "lost-get") && !strcmp(tx, "Get") && gets_sent == 2))) {
        lost = 1;
        return;
    }
    assert(write(1, tx, used) == used);
    read_exact(packet, 2);
    unsigned n = 256 * packet[0] + packet[1];
    assert(n >= 5 && n <= sizeof packet);
    read_exact(packet + 2, n - 2);
    text("\r\nSEND OK\r\n");
    if (!strcmp(fault, "bad-header") && !strcmp(tx, "Next"))
        packet[n - 2] ^= 1;
    if (!strcmp(fault, "silence") && (!strcmp(tx, "Get") || !strcmp(tx, "Retry")))
        return;
    if (!strcmp(tx, "Get")) {
        ++gets_sent;
        if (gets_sent == 3 && (!strcmp(fault, "split") || !strcmp(fault, "split-one"))) {
            unsigned first = !strcmp(fault, "split") ? 2 : 1;
            ipd(packet, first);
            ipd(packet + first, n - first);
            return;
        }
        if (gets_sent == 3 && !strcmp(fault, "drop")) return;
        if (gets_sent == 3 && !strcmp(fault, "truncated")) {
            ipd(packet, n / 2);
            return;
        }
        if (gets_sent == 3 && !strcmp(fault, "oversize")) {
            text("\r\n+IPD,9999:");
            return;
        }
        if (gets_sent == 3 && !strcmp(fault, "bad-size")) {
            text("\r\n+IPD,1x:");
            return;
        }
        if (gets_sent == 3 && !strcmp(fault, "early-eof")) {
            const byte eof[] = {0, 5, 0, 0, 2};
            ipd(eof, sizeof eof);
            return;
        }
        if (gets_sent == 3 && !strcmp(fault, "checksum")) packet[n - 2] ^= 1;
        if (gets_sent % 8 == 0 && !strcmp(fault, "sequence")) {
            packet[n - 1] ^= 1;
            if (gets_sent > 96) exit(4);
        }
    }
    if (!strcmp(fault, "persistent") && (!strcmp(tx, "Get") || !strcmp(tx, "Retry")))
        packet[n - 1] ^= 1;
    ipd(packet, n);
}

static void write_port(Z80EX_CONTEXT *cpu, word port, byte val, void *ctx) {
    if (port == 0x243b) selected = val;
    if (port == 0x253b) regs[selected] = val;
    if (port == 0x153b) {
        assert(!(val & 0x40));  // ESP UART, not the Pi
        if (val & 0x10) divisor = (divisor & 0x3fff) | ((val & 7) << 14);
    }
    if (port == 0x143b) {
        if (val & 128) divisor = (divisor & ~0x3f80) | ((val & 127) << 7);
        else divisor = (divisor & ~127) | val;
    }
    if (port != 0x133b) return;
    assert(divisor);
    if (tx_done < cycles) tx_done = cycles;
    tx_done += 10 * divisor; // 8N1 with a 64-byte TX FIFO
    assert(used + 1 < sizeof tx);
    tx[used++] = val;
    tx[used] = 0;
    if (want) {
        if (used != want) return;
        exchange();
        want = 0;
    } else {
        if (val != '\n') return;
        if (sscanf(tx, "AT+CIPSENDEX=%u", &want) == 1) {
            // While waiting for the ESP prompt, receive unrelated serial
            // data instead. No request should reach the server this time.
            if (!lost && gets_sent == 3 && !strncmp(fault, "noise", 5)) {
                unsigned length = atoi(fault + 5);
                byte data[1024];
                assert(length && length <= sizeof data);
                memset(data, 'x', length);
                ipd(data, length);
                want = 0;
                lost = 1;
            } else if (!lost && gets_sent == 3 && !strcmp(fault, "busy")) {
                text("\r\nbusy p...\r\n");
                want = 0;
                lost = 1;
            } else text("\r\nOK\r\n> ");
        }
        else if (!strcmp(tx, "AT+CIPSTART=\"TCP\",\"192.0.2.10\",2048\r\n")) {
            assert(++connects == 1);
            if (!strcmp(fault, "connect-error")) text("\r\nERROR\r\n");
            else if (!strcmp(fault, "connect-fail")) text("\r\nFAIL\r\n");
            else if (strcmp(fault, "connect-silence")) {
                text("\r\nCONNECT\r\n\r\nOK\r\n");
                if (!strcmp(fault, "connect-delay")) arrival += 3 * clock_hz;
            }
        }
        else if (sscanf(tx, "AT+UART_CUR=%u", &rate) == 1) {
            ticks = (10 * clock_hz + rate / 2) / rate;
            text("\r\nOK\r\n");
        } else if (!strcmp(tx, "\r\n") || !strcmp(tx, "AT+CIPCLOSE\r\n")) text("\r\nERROR\r\n");
        else if (!strcmp(tx, "ATE0\r\n")) text("\r\nOK\r\n");
        else { fprintf(stderr, "Unexpected ESP command %s\n", tx); exit(2); }
    }
    used = 0;
}

static void service(Z80EX_CONTEXT *cpu, int pc) {
    word sp = get(SP), ret = mem[sp] + 256 * mem[sp+1];
    set(SP, sp+2);
    if (pc == 16) {
        fputc(get(AF) >> 8, stderr);
    } else {
        byte call = mem[ret++];
        word bc = get(BC), hl = get(HL), af = get(AF) & ~1;
        switch (call) {
        case 0x94: set(DE, 1); af |= 1; break; // IDE_BANK
        case 0x95: break;
        case 0x9a:
            if ((bc >> 8) == 1) af = 0x100;
            else if (!strcmp(fault, "open") && !strcmp((char *)mem + hl, "/denied")) af |= 1;
            else {
                assert(!file);
                file = fopen(path, "wb");
                assert(file);
                ++opens;
                af = 0x200;
            }
            break;
        case 0x9b:
            if (file) {
                fclose(file);
                file = NULL;
                if (!strcmp(fault, "close")) af |= 1;
            }
            break;
        case 0x9d: memcpy(mem + hl, "192.0.2.10", 10); set(BC, 10); break;
        case 0x9e:
            assert(file && hl + bc <= sizeof mem);
            if (++writes == 2 && !strcmp(fault, "short")) --bc;
            if (writes == 2 && !strcmp(fault, "write")) af |= 1;
            assert(fwrite(mem + hl, 1, bc, file) == bc);
            set(BC, bc);
            break;
        default: fprintf(stderr, "Unexpected rst 8 call %02x\n", call); exit(2);
        }
        set(AF, af);
    }
    set(PC, ret);
}

int main(int argc, char **argv) {
    assert(argc == 4 || argc == 5);
    regs[0x11] = argc == 5 ? atoi(argv[4]) : 0;
    assert(regs[0x11] < 8);
    clock_hz = clocks[regs[0x11]];
    ticks = (10 * clock_hz + rate / 2) / rate;
    path = argv[2];
    fault = argv[3];
    FILE *program = fopen(argv[1], "rb");
    assert(program && fread(mem+0x2000, 1, 8192, program) > 0);
    fclose(program);
    regs[1] = 0x31;
    regs[14] = 10;
    Z80EX_CONTEXT *cpu = z80ex_create(read_mem, NULL, write_mem, NULL,
                                      read_port, NULL, write_port, NULL, NULL, NULL);
    set(PC, 0x2000);
    set(SP, 0xe000);
    set(HL, 0);
    while (get(PC)) {
        word pc = get(PC);
        if (pc == 8 || pc == 16) service(cpu, pc);
        else if (mem[pc] == 0xed && mem[pc+1] == 0x30) { // Z80N MUL D,E
            word de = get(DE);
            set(DE, (de >> 8) * (de & 255));
            set(PC, pc + 2);
            cycles += 8;
        } else cycles += z80ex_step(cpu);
        if (cycles > 4000000000ULL) return 4;
    }
    fprintf(stderr, "\nopens=%d writes=%d requests=%d peak_rx=%u cycles=%llu "
            "baud=%u divisor=%u max_gap=%.4f\n", opens, writes, requests, peak,
            (unsigned long long)cycles, link_rate, link_divisor, (double)max_gap / clock_hz);
    assert(!file && connects == 1);
    z80ex_destroy(cpu);
    return 0;
}
