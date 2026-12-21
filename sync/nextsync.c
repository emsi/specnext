/* 
 * Part of Jari Komppa's zx spectrum next suite 
 * https://github.com/jarikomppa/specnext
 * released under the unlicense, see http://unlicense.org 
 * (practically public domain) 
 */

/*
One of the reasons why this code is confusing is that there's various
layers in play.

- Dot command harness. For a while we can exit cleanly without much of a hassle.
  Some things are done at this level, like printing out help.
- Runtime proper. Have altered system state, needs a lot of cleanup. This starts from
  printversion() onwards.
- Talking to UART. Things may go wrong here. Different UART speeds need different
  settings, and these are not exact, so some drifting may happen if we're unlucky 
  (or have calculated things wrong). 
- Talking to ESP through UART. A lot of things can go wrong here. There are different
  ESP firmwares that may act slightly differently. Network environment may change the
  behavior too.
- Talking to nextsync server through ESP through UART. The nextsync server is, luckily,
  something we control again so it's not a complete unknown. Also, network stacks on
  PCs are more stable than what we have on the speccy side so we can largely ignore it.  

*/

#include "nextsync.h"

#define TIMEOUT 20000
#define TIMEOUT_FLUSHUART 10000
// One poll window is about 0.5 s at 28 MHz. TCP setup can also involve
// name resolution and SYN retransmissions. Keep the packet prompt fast.
#define CONNECT_WINDOWS 12
#define BUFSIZE 2048
#define MAX_RETRIES 4

//#define SYNCSLOW
//#define SYNCFAST

// See calc_prescalar.c for the prescalar calculation code
static const unsigned short prescalar_values[] = {
  243,   248,   256,   260,   269,   278,   286,   234, // (0) 115200
  486,   496,   512,   521,   538,   556,   573,   469, // (1) 57600
  729,   744,   767,   781,   807,   833,   859,   703, // (2) 38400
  896,   914,   943,   960,   992,  1024,  1056,   864, // (3) 31250
 1458,  1488,  1535,  1563,  1615,  1667,  1719,  1406, // (4) 19200
 2917,  2976,  3069,  3125,  3229,  3333,  3438,  2813, // (5) 9600
 5833,  5952,  6138,  6250,  6458,  6667,  6875,  5625, // (6) 4800
11667, 11905, 12277, 12500, 12917, 13333, 13750, 11250, // (7) 2400
  122,   124,   128,   130,   135,   139,   143,   117, // (8) 230400
   61,    62,    64,    65,    67,    69,    72,    59, // (9) 460800
   49,    50,    51,    52,    54,    56,    57,    47, // (10) 576000
   30,    31,    32,    33,    34,    35,    36,    29, // (11) 921600
   24,    25,    26,    26,    27,    28,    29,    23, // (12) 1152000
   19,    19,    20,    20,    21,    21,    22,    18, // (13) 1500000
   14,    14,    15,    15,    16,    16,    17,    14, // (14) 2000000
};

// Uart setup based on code by D. ‘Xalior’ Rimron-Soutter
void setupuart(char mode)
{
   unsigned short prescalar = prescalar_values[mode * 8 + (readnextreg(0x11) & 0x07)];
   
   UART_CTL = (UART_CTL & 0x40) | 0x10 | (unsigned char)(prescalar >> 14);
   UART_RX = 0x80 | (unsigned char)(prescalar >> 7);
   UART_RX = (unsigned char)(prescalar) & 0x7f;
}

// Status bits clear on read. Keep evidence even if Retry recovers the data.
unsigned char uart_status()
{
    unsigned char status = UART_TX;
    if (status & 0x44) uart_errors |= status;
    return status;
}

// Just flush as much as is in the queue right now.
void flush_uart()
{
    unsigned short budget = BUFSIZE;
    while (budget-- && (uart_status() & 1))
    {
        UART_RX;
    }
} 

// Do the maximum effort to empty the uart.
void flush_uart_hard()
{
    unsigned short timeout = TIMEOUT_FLUSHUART;
    unsigned short budget = BUFSIZE;
    while (timeout)
    {
        if (uart_status() & 1)
        {
            UART_RX;
            if (!--budget) return;
            timeout = TIMEOUT_FLUSHUART;
        }
        timeout--;
    }
}

unsigned char receive_slow()
{
#ifdef SYNCSLOW
    unsigned short timeout = 200;
#else
    unsigned short timeout = 20;
#endif    
    while (timeout && !(uart_status() & 1))
    { 
        // wait for data.
        timeout--; 
    }
    if (!timeout) return 0;
    return UART_RX;
}

unsigned char send(const char *b, unsigned char bytes)
{
    unsigned short timeout = TIMEOUT;
    unsigned char t;
    while (bytes)
    {
        // busy wait until byte is transmitted
        do
        {
            timeout--;
            t = uart_status();
        }
        while ((t & 2) && timeout); // bit 1 = 1 if the Tx buffer is full
        
        if (!timeout) return 1;
        UART_TX = *b;

        gPort254 = *b & 7;
        b++;
        bytes--;
    }
    gPort254 = 0;

    // On later core versions, UART Tx buffer size is 64 not 1, so bytes are accepted faster but still
    // sent at the same rate. To preserve previous timings, wait for buffer to empty before continuing.
    // On core versions where flag bit 4 does not exist yet, skip this Tx buffer flush.
    if (corever >= 0x310a) // 3.01.10
    {
        timeout = TIMEOUT;
        do
        {
            timeout--;
            t = uart_status();
        }
        while (!(t & 16) && timeout); // bit 4 = 1 if the Tx buffer is empty
    }
    return timeout == 0;
}

// Read exactly one ESP +IPD body. Never drain bytes from the next indication.
unsigned short bufinput(char *buf, unsigned short room)
{
#ifdef SYNCSLOW
    unsigned short timeout = 2000; // receive_slow polls ten times longer
#else
    unsigned short timeout = TIMEOUT;
#endif
    unsigned short size = 0, ofs = 0;
    unsigned char r, digits = 0;
    while (receive_slow() != '+')
        if (!--timeout) return 0;
    if (receive_slow() != 'I' || receive_slow() != 'P' ||
        receive_slow() != 'D' || receive_slow() != ',') return 0;
    while ((r = receive_slow()) != ':')
    {
        if (r < '0' || r > '9' || ++digits > 4) return 0;
        size = mulby10(size) + r - '0';
        if (size > room) return 0;
    }
    timeout = TIMEOUT;
    while (ofs < size)
    {
        ofs += receive(buf + ofs, size - ofs);
        if (!--timeout) return 0;
    }
    return size;
}

enum { AT_OK, AT_FAILED, AT_REJECTED, AT_TIMED_OUT };

unsigned char atcmd_wait(char *cmd, char *expect, char expectlen, char *buf, unsigned char windows)
{
    unsigned short len = 0, timeout = TIMEOUT, count, start;
    unsigned char retrycount = 5, l = 0;
    unsigned char connecting = windows > 1;
    while (cmd[l])
    {
        if (l == 255) return AT_FAILED;
        l++;
    }
retryatcmd:
    flush_uart();
    if (send(cmd, l)) return AT_FAILED;
    if (!expectlen) return AT_OK;
    while (len < BUFSIZE)
    {
        // Continue waiting for the same response, without sending another
        // CIPSTART or losing a partial token at the window boundary.
        if (!--timeout)
        {
            if (!--windows) return AT_TIMED_OUT;
            timeout = TIMEOUT;
        }
        count = receive(buf + len, BUFSIZE - len);
        if (!count) continue;
        // Only newly received bytes and a possible partial match matter.
        // Our longest response token is ERROR (five characters).
        start = len > 4 ? len - 4 : 0;
        len += count;
        if (strinstr(buf + start, expect, len - start, expectlen)) return AT_OK;
        if (connecting && (strinstr(buf + start, "ERROR", len - start, 5) ||
                           strinstr(buf + start, "FAIL", len - start, 4)))
            return AT_REJECTED;
        if (strinstr(buf + start, "busy", len - start, 4))
        {
            if (!retrycount--) return AT_FAILED;
            flush_uart_hard();
            len = 0;
            goto retryatcmd;
        }
    }
    return AT_FAILED;
}

#define atcmd(cmd, expect, size, buf) atcmd_wait(cmd, expect, size, buf, 1)

// A reply may span several ESP indications, even between its two size bytes.
// Return payload length plus checksum and sequence (>=3), or zero on failure.
unsigned short cipxfer(char *cmd, unsigned char cmdlen, unsigned char *output)
{
    char cipsendcmd[] = "AT+CIPSENDEX=0\r\n";
    unsigned short received = 0, expected = 0, r;
    cipsendcmd[13] = '0' + cmdlen;
    if (atcmd(cipsendcmd, ">", 1, output)) return 0;
    flush_uart();
    if (send(cmd, cmdlen)) return 0;
    do
    {
        r = bufinput(output + received, (expected ? expected : BUFSIZE) - received);
        if (!r) return 0;
        received += r;
        if (!expected && received >= 2)
        {
            expected = ((unsigned short)output[0] << 8) | output[1];
            if (expected < 5 || expected > BUFSIZE || received > expected) return 0;
        }
    }
    while (!expected || received < expected);
    if (checksum(output + 2, received - 5)) return 0;
    return received - 2;
}

#ifndef SYNCSLOW
// With integer divisors, even the nearest 2 Mbaud setting is about
// 3% off at 31, 33 and 27 MHz. Keep both UARTs on the same nominal rate.
unsigned char fastmode()
{
#ifdef SYNCFAST
    unsigned char video = readnextreg(0x11) & 7;
    return (video == 4 || video >= 6) ? 13 : 14;
#else
    return 12;
#endif
}

char gofast(char *inbuf)
{
    unsigned char mode = fastmode();
#ifdef SYNCFAST
    if (mode == 13)
        atcmd("AT+UART_CUR=1500000,8,1,0,0\r\n", "", 0, inbuf);
    else
        atcmd("AT+UART_CUR=2000000,8,1,0,0\r\n", "", 0, inbuf);
#else
    atcmd("AT+UART_CUR=1152000,8,1,0,0\r\n", "", 0, inbuf);
#endif
    setupuart(mode);
    flush_uart_hard();
    if (atcmd("\r\n", "ERROR", 5, inbuf))
    {
        println("Can't talk to esp fast");
        return 1;
    }     
    return 0;
}
#endif

// Retry a lost, corrupt or misnumbered packet in place first. A whole-file
// restart is only for persistent loss of sequence, once per file at most.
enum { COMPLETE, FAILED, SKIPPED };

char transfer(char *fn, unsigned char fnlen, unsigned char *inbuf, unsigned long size)
{
    unsigned char *dp = inbuf + 2;
    unsigned char filehandle, packetno, attempts, restarted = 0;
    unsigned long left;
    unsigned short len;
restart:
    packetno = 0;
    left = size;
    filehandle = createfilewithpath(fn);
    if (!filehandle)
    {
        println("Unable to open file");
        return SKIPPED;
    }
    for (;;)
    {
        len = cipxfer("Get", 3, inbuf);
        attempts = 0;
        for (;;)
        {
            // If Get never reached the server, Retry returns the preceding
            // frame. The first header even shares packet number zero.
            unsigned char previous = attempts && len &&
                ((left == size && !restarted && len == fnlen + 8 && dp[4] == fnlen &&
                  !memcmp(dp + 5, fn, fnlen)) ||
                 (left == size && restarted && len == 7 && !memcmp(dp, "Back", 4)) ||
                 (left != size && dp[len - 1] == (unsigned char)(packetno - 1)));
            if (!previous && len && dp[len - 1] == packetno &&
                (len > 3 || !left) && len - 3 <= left &&
                !(len == 8 && left != 5 && !memcmp(dp, "Error", 5))) break;
            if (++attempts > MAX_RETRIES)
            {
                fclose(filehandle);
                if (len && !restarted)
                {
                    restarted = 1;
                    flush_uart_hard();
                    len = cipxfer("Restart", 7, inbuf);
                    if (len == 7 && !memcmp(dp, "Back", 4)) goto restart;
                }
                println("Transfer failed at byte");
                printnum(size - left);
                return FAILED;
            }
            flush_uart_hard();
            if (previous) len = cipxfer("Get", 3, inbuf);
            else len = cipxfer("Retry", 5, inbuf);
        }
        len -= 3;
        if (!len) break;
        if (fwrite(filehandle, dp, len) != len)
        {
            fclose(filehandle);
            println("SD write failed at byte");
            printnum(size - left);
            return FAILED;
        }
        left -= len;
        packetno++;
    }
    if (fclose(filehandle))
    {
        println("SD close failed");
        return FAILED;
    }
    return COMPLETE;
}

void main()
{                                 //1234567890123456789012
    const char *cipstart_prefix  = "AT+CIPSTART=\"TCP\",\"";
    const char *cipstart_postfix = "\",2048\r\n";
    const char *conffile         = "c:/sys/config/nextsync.cfg";
    char fn[256];
    unsigned char inbuf[BUFSIZE];
    char scratch[288];
    unsigned char fnlen;
    unsigned long filelen;
    unsigned char *dp = inbuf + 2;
    unsigned char success = 0, skipped = 0;
    unsigned short len = 0;     
    unsigned char nextreg6;
    unsigned char nextreg7;
    char fastuart = 0;
    unsigned char filehandle = 0;
    unsigned char retrycount;
	
	scr_ct = *((char *)23692); // grab old value of screen counter

    len = parse_cmdline(fn);

    if (!len)
        filehandle = fopen((char*)conffile, 1); // read + open existing
        
    if ((len && fn[0] == '-') || (!len && filehandle == 0))
    {
        // Probably asking for help.
		printhelp();
        goto terminate;
    }
        
    if (*fn)
    {
        conprint("Setting server to:");
        conprint(fn);
        conprint("\r-> ");
        conprint((char*)conffile);
        conprint("\r");
        memcpy((char*)inbuf, (char*)conffile, 27);     // Constants are located below $4000, so copy
        filehandle = createfilewithpath((char*)inbuf); // filename into temp buffer to keep IDE_PATH happy.
        if (filehandle == 0)
        {
            conprint("Failed to open file\r");
            goto terminate;
        }
        
        if (fwrite(filehandle, fn, len) != len)
        {
            fclose(filehandle);
            conprint("Write failed\r");
            goto terminate;
        }
        if (fclose(filehandle)) goto terminate;
        conprint("Ok\r");
        goto terminate;
    }

    len = fread(filehandle, fn, 255);
    fclose(filehandle);
    fn[len] = 0;

    nextreg6 = readnextreg(0x06);
    writenextreg(0x06, nextreg6 & 0x7d); // disable turbo key & 50/60 switch (leave other bits alone)
    nextreg7 = readnextreg(0x07);
    writenextreg(0x07, 3); // 28MHz
              
	*((char *)23692) = 255; // disable scroll? prompt
	printversion();

    // read Next core version - e.g. 3.01.10 will be 0x310a
    corever = readnextreg(0x01) * 256 + readnextreg(0x0e);

    // select esp uart, set 17-bit prescalar top bits to zero
    UART_CTL = 16; 
    // set the baud rate (default)
    setupuart(0);

    if (atcmd("\r\n", "ERROR", 5, inbuf)) 
    {
#ifndef SYNCSLOW
        // Maybe we're already going fast?
        fastuart = 1;
        setupuart(fastmode());
        flush_uart_hard();
        if (atcmd("\r\n", "ERROR", 5, inbuf)) 
        {
#endif
            println("Can't talk to esp.\nResetting esp, try again.");
            // reset esp
            writenextreg(0x02, 128);
            // wait for 5+ frames
            for (len = 0; len < 10000; len++);
            writenextreg(0x02, 0);
            goto bailout;
#ifndef SYNCSLOW
        }
#endif        
        // if we get this far, esp was already at the fast rate
        // (which can happen if you reset the next while
        // transfer is going on)
    }

#ifndef SYNCSLOW
    if (!fastuart && gofast(inbuf))
        goto bailout;
#endif

#ifdef SYNCFAST
    println(fastmode() == 13 ? "UART 1500000" : "UART 2000000");
#elif defined(SYNCSLOW)
    println("UART 115200");
#else
    println("UART 1152000");
#endif
    atcmd("ATE0\r\n", "OK", 2, inbuf); // command echo off; if on, we might match server name as OK/ERROR/BUSY =)

    println("Connecting to ");
    println(fn);

    // Try disconnecting a few times just in case.
    retrycount = 10;
    while (retrycount && atcmd("AT+CIPCLOSE\r\n", "ERROR", 5, inbuf)) { retrycount--; }

    memcpy(scratch, cipstart_prefix, 19);
    memcpy(scratch+19, fn, len);
    memcpy(scratch+19+len, cipstart_postfix, 9); // take care to copy the terminating zero

    uart_errors = 0; // ignore transients while switching rates
    len = atcmd_wait(scratch, "OK", 2, inbuf, CONNECT_WINDOWS);
    if (len != AT_OK)
    {
        if (len == AT_TIMED_OUT) println("ESP connect timeout");
        else if (len == AT_REJECTED) println("ESP connect ERROR or FAIL");
        else println("ESP send failed or busy");
        goto bailout;
    }
        
    println("Handshake..");
    for (retrycount = 0; retrycount <= MAX_RETRIES; ++retrycount)
    {
        len = cipxfer("Sync3", 5, inbuf);
        if (len == 12 && !memcmp(dp, "NextSync3", 9)) break;
        flush_uart_hard();
    }
    if (retrycount > MAX_RETRIES)
    {
        println("Handshake failed");
        goto closeconn;
    }

    println("Connected\r");
    for (;;)
    {
        len = cipxfer("Next", 4, inbuf);
        retrycount = 0;
        while (len < 8 || len != 8 + dp[4] || dp[len - 1] ||
               (!dp[4] && (dp[0] | dp[1] | dp[2] | dp[3])))
        {
            if (++retrycount > MAX_RETRIES)
            {
                println("File header failed");
                goto closeconn;
            }
            flush_uart_hard();
            // A cached EOF or handshake means Next itself was lost.
            if (len == 3 || (len == 12 && !memcmp(dp, "NextSync3", 9)))
                len = cipxfer("Next", 4, inbuf);
            else
                len = cipxfer("Retry", 5, inbuf);
        }
        fnlen = dp[4];
        if (!fnlen) break;
        filelen = ((unsigned long)dp[0] << 24) | ((unsigned long)dp[1] << 16)
                | ((unsigned long)dp[2] << 8) | dp[3];
        memcpy(fn, dp + 5, fnlen);
        fn[fnlen] = 0;
        println(fn);
        switch (transfer(fn, fnlen, inbuf, filelen))
        {
            case FAILED: goto closeconn;
            // Next without EOF leaves this file pending on the server.
            case SKIPPED: skipped = 1; break;
        }
    }
    success = !skipped;
    
closeconn:
    println("Shutting down..");
    cipxfer("Bye", 3, inbuf);
    atcmd("AT+CIPCLOSE\r\n", "", 0, inbuf);
bailout:
    if (uart_errors & 4) println("UART RX overflow");
    if (uart_errors & 64) println("UART framing error");
    atcmd("AT+UART_CUR=115200,8,1,0,0\r\n", "", 0, inbuf);
    if (success) println("All done");
    else println("Sync incomplete");
    writenextreg(0x07, nextreg7); // restore cpu speed
    writenextreg(0x06, nextreg6); // restore turbo key & 50/60 switch
	*((char *)23692) = scr_ct; // restore old value of scr_ct
terminate:
    return;
}
