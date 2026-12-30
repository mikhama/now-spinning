#!/usr/bin/env python3
"""Bench test for a PZEM-004T (V3/V4, Modbus-RTU over TTL serial) on a Raspberry Pi.

Read-only: it never writes settings to the PZEM or resets its energy counter.

    python pzem_test.py                      print one reading per second
    python pzem_test.py --port /dev/ttyAMA1  use another serial port
    python pzem_test.py --csv run1.csv       also save the readings

While it runs, type a word (idle, start, play, stop) and press Enter to mark
the following readings with it. Ctrl+C stops and prints a summary per label.
"""
import argparse
import csv
import select
import struct
import sys
import time
from datetime import datetime

import serial  # pip install pyserial

ADDRESS = 0xF8       # general address: works when only one PZEM is connected
REGISTERS = 10
REPLY_LENGTH = 3 + REGISTERS * 2 + 2


class PzemError(Exception):
    pass


def crc16(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return struct.pack("<H", crc)


def build_request():
    body = struct.pack(">BBHH", ADDRESS, 0x04, 0x0000, REGISTERS)
    return body + crc16(body)


def parse_reply(reply):
    if not reply:
        raise PzemError("no reply")
    if len(reply) == 5 and reply[1] == 0x84 and crc16(reply[:3]) == reply[3:]:
        raise PzemError(f"PZEM returned error code {reply[2]}")
    if len(reply) != REPLY_LENGTH:
        raise PzemError(f"incomplete reply ({len(reply)} of {REPLY_LENGTH} bytes): {reply.hex(' ')}")
    if crc16(reply[:-2]) != reply[-2:]:
        raise PzemError(f"checksum error: {reply.hex(' ')}")
    if reply[1] != 0x04 or reply[2] != REGISTERS * 2:
        raise PzemError(f"unexpected reply: {reply.hex(' ')}")
    r = struct.unpack(f">{REGISTERS}H", reply[3:-2])
    return {
        "voltage_v": r[0] / 10,
        "current_a": (r[1] | r[2] << 16) / 1000,   # 32-bit values: low word first
        "power_w": (r[3] | r[4] << 16) / 10,
        "frequency_hz": r[7] / 10,
        "power_factor": r[8] / 100,
    }


def read_pzem(port):
    port.reset_input_buffer()
    port.write(build_request())
    port.flush()
    return parse_reply(port.read(REPLY_LENGTH))


def typed_label():
    """Return a line typed by the user, or None. Never blocks."""
    if sys.stdin.isatty() and select.select([sys.stdin], [], [], 0)[0]:
        return sys.stdin.readline().strip() or None
    return None


def print_summary(samples, failures):
    print(f"\n{sum(map(len, samples.values()))} good readings, {failures} failed")
    for label, rows in samples.items():
        watts = [r["power_w"] for r in rows]
        amps = [r["current_a"] for r in rows]
        print(f"  {label:<10} {len(rows):>4} readings   "
              f"power min {min(watts):.1f} / avg {sum(watts) / len(watts):.1f} / max {max(watts):.1f} W   "
              f"current {min(amps):.3f} to {max(amps):.3f} A")


def main():
    parser = argparse.ArgumentParser(description="PZEM-004T bench test")
    parser.add_argument("--port", default="/dev/ttyAMA5",
                        help="serial port (default: UART5 on a Pi 4)")
    parser.add_argument("--baud", type=int, default=9600)
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between readings")
    parser.add_argument("--csv", help="also save readings to this new file")
    args = parser.parse_args()

    try:
        port = serial.Serial(args.port, args.baud, timeout=0.5, write_timeout=1)
    except serial.SerialException as error:
        sys.exit(f"Cannot open {args.port}: {error}\n"
                 "Check for dtoverlay=uart5 in /boot/firmware/config.txt, reboot, then run: ls /dev/ttyAMA*\n"
                 "If the port has another name, pass it with --port.")

    try:
        output = open(args.csv, "x", newline="") if args.csv else None
    except OSError as error:
        sys.exit(f"Cannot create {args.csv}: {error}")
    writer = csv.writer(output) if output else None
    if writer:
        writer.writerow(["time", "label", "voltage_v", "current_a", "power_w",
                         "frequency_hz", "power_factor", "error"])

    label, samples, failures, in_a_row = "unlabelled", {}, 0, 0
    print(f"Reading {args.port}. Type a label and press Enter to mark a phase. Ctrl+C stops.")
    try:
        while True:
            started = time.monotonic()
            label = typed_label() or label
            now = datetime.now()
            try:
                row = read_pzem(port)
            except PzemError as error:
                failures += 1
                in_a_row += 1
                print(f"{now:%H:%M:%S}  FAILED: {error}")
                if in_a_row == 5:
                    print("  Five failures in a row. Is 230 V reaching the PZEM? It cannot answer without it.\n"
                          "  If it is, unplug the mains, then check the VCC, RX, TX and GND wires.")
                if writer:
                    writer.writerow([now.isoformat(), label, "", "", "", "", "", error])
            else:
                in_a_row = 0
                samples.setdefault(label, []).append(row)
                print(f"{now:%H:%M:%S}  {row['voltage_v']:6.1f} V  {row['current_a']:6.3f} A  "
                      f"{row['power_w']:6.1f} W  {row['frequency_hz']:4.1f} Hz  "
                      f"PF {row['power_factor']:.2f}  [{label}]")
                if writer:
                    writer.writerow([now.isoformat(), label, *row.values(), ""])
            if output:
                output.flush()
            time.sleep(max(0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        print_summary(samples, failures)
    except serial.SerialException as error:
        print_summary(samples, failures)
        sys.exit(f"Serial port error: {error}")
    finally:
        port.close()
        if output:
            output.close()


if __name__ == "__main__":
    main()
