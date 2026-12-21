# Diagnosing stalled NextSync transfers

## What happens between bursts

The PC sends one response per request. The [ESP-01](https://wiki.specnext.dev/ESP8266-01)
handles TCP over Wi-Fi. Its RX and TX pins connect to a UART inside the
Next's FPGA. The client selects that UART at
[$153B](https://wiki.specnext.dev/NextPort%3A%24153B), polls status and writes
at [$133B](https://wiki.specnext.dev/NextPort%3A%24133B), and reads at $143B.
The [ESP UART command](https://docs.espressif.com/projects/esp-at/en/release-v2.1.0.0_esp8266/AT_Command_Set/Basic_AT_Commands.html)
selects 8 data bits, one stop bit, no parity and no hardware flow control.

For each block the Next asks the ESP for a send prompt, sends `Get`, reads
one or more `+IPD` messages, validates the frame and writes the data to SD.
Only then does it request another block. Some gaps are normal. A slow SD
write delays the next request. The server does not stream the next block
into the UART during that write.

| Command | Requested baud | Raw ceiling in bytes/s | Time to fill 512 unread bytes |
| --- | ---: | ---: | ---: |
| .syncslow | 115,200 | 11,520 | 44.44 ms |
| .sync | 1,152,000 | 115,200 | 4.44 ms |
| .syncfast on timings 4, 6, 7 | 1,500,000 | 150,000 | 3.41 ms |
| .syncfast on other timings | 2,000,000 | 200,000 | 2.56 ms |

These are serial limits at ten bits per byte. Actual file speed also depends
on the ESP, network, CPU and SD card. A default frame occupies 1,029 bytes
before ESP framing, so the Next must drain the UART while bytes arrive.
At 28 MHz and 2 Mbaud there are 140 CPU cycles per byte. The assembly loop
takes about 107 standard Z80 cycles per byte when data is ready, excluding
entry, exit and hardware wait states. The server's `-s` reduces each data
frame to 261 bytes or less. It leaves the baud rate unchanged.

The [video timing register and UART divisor](https://explorer.specnext.dev/documentation/manual/rev3/chapter/22)
matter even with the CPU in turbo mode. At 29.464286 MHz the old fast
divisor of 14 produced 2.105 Mbaud, 5.23% above the ESP request. Dividing
by 15 gives 1.964 Mbaud. The new table minimizes rate error. On the 31, 33
and 27 MHz clocks the fast client requests 1.5 Mbaud on both ends because
even the best divisor at 2 Mbaud misses by about 3%. The maximum nominal
error across these commands and timings is now under 2.1%. Physical
oscillators and ESP firmware can introduce additional error.

## Reproducible failures

The [v1.2 client](https://github.com/Threetwosevensixseven/specnext/blob/nextsync_v1.2/sync/nextsync.c)
searched its entire accumulated response for the ESP prompt and `busy` on
every poll, including empty polls. The cost of waiting for a missing prompt
grew with the amount of stale input. The new client searches only new data
and the few previous bytes that can complete a token.

The Z80Ex driver injected an unrelated `+IPD` message instead of the prompt
after three successful data requests. These are maximum gaps between requests
in **simulated CPU seconds** at 28 MHz for the official release binaries
and the SDCC 4.0 builds. The standard server timeout is 30 seconds.

| Stale bytes | v1.2 .sync | v1.2 .syncfast | 1.2+ .sync | 1.2+ .syncfast |
| ---: | ---: | ---: | ---: | ---: |
| 32 | 11.45 | 11.44 | 0.64 | 0.64 |
| 128 | 34.72 | 34.72 | 0.64 | 0.64 |
| 256 | 65.44 | 65.44 | 0.64 | 0.64 |

Another failure involved a bad sequence number. The old counter reset after
one good packet, so intermittent errors could keep restarting the whole file.
Dropping the third data response for a 213,504-byte file on the updated
server caused both release clients to reopen the destination and request
a restart. With the new clients the destination opened once, one retry
recovered the block, and all bytes matched.

Run `./sync/build.sh` and `python3 -B sync/tests/test_dot.py` from the
repository root. The tests execute the binaries against the Python server,
clock the serial input, check FIFO occupancy and inject framing, storage
and recovery failures. They model ESP responses and OS calls. They cannot
establish which fault occurred on a physical Next or reproduce actual
signal quality, firmware scheduling, Wi-Fi latency or SD timing.

## Opening the connection

The initial 1.2+ build used the send-prompt timeout for TCP setup too.
An 800 ms ESP response reproduced `Unable to connect` in all three commands
before the first protocol request. Version 1.3 gives `AT+CIPSTART` twelve
polling windows, roughly 5–6 seconds at 28 MHz. The client proceeds as soon
as it sees `OK` and reports an explicit `ERROR` or `FAIL` immediately.
There is no sleep between blocks. Normal send prompts still use one window.
The server's socket timeout applies after TCP connection establishment.

## Checking a real Next

1. Keep a working command outside the update queue. Install one new command
   in the SD card's `/dot/` directory and try it with the current server.
   Check for the `NextSync 1.3` banner and the requested UART rate.
2. Restart the updated server from the usual sync root with `-s`. Run
   `.sync` twice, keeping the same IP and drive. Look for `Checkpointed`
   after each completed file and zero pending on the second successful run.
   The startup count includes files already in the checkpoint.
3. If interrupted, the current file starts again at byte zero. Check the
   last offset, retry and restart counts. A large `wait for request` includes
   the network, ESP and Next. Large `prepare` or `send` times point to
   local processing or a blocked socket. Use `-v` for individual requests.
4. Check the Next screen just before shutdown. `UART RX overflow` means the
   UART reported a full receive buffer that lost data. `UART framing error`
   points to a serial timing or signal problem. The client remembers both
   flags even if a retry succeeds. Older cores may lack these diagnostics.
5. If stable, try the default packet size and then `.syncfast`, changing one
   setting at a time. If problems persist at 256 bytes, try `.syncslow`.
   Compare the SD copy of a large test file with the source after transfer.
