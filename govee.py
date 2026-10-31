#!/usr/bin/env python3
"""Control Govee BLE lights.

  govee.py scan
  govee.py [-d ADDR|all] on | off
  govee.py [-d ADDR|all] brightness 0-100
  govee.py [-d ADDR|all] color RRGGBB
"""
import argparse
import asyncio

from bleak import BleakClient, BleakScanner

CHAR = "00010203-0405-0607-0809-0a0b0c0d2b11"


def packet(cmd: int, payload: bytes) -> bytes:
    body = bytes([0x33, cmd]) + payload
    body = body.ljust(19, b"\x00")
    chk = 0
    for b in body:
        chk ^= b
    return body + bytes([chk])


async def find(addr: str):
    devs = await BleakScanner.discover(timeout=8)
    govee = [d for d in devs if (d.name or "").startswith(("GVH", "ihoment", "Govee"))]
    if addr != "all":
        govee = [d for d in govee if d.address.upper() == addr.upper()]
    return govee


async def send(dev, pkt: bytes):
    async with BleakClient(dev, timeout=20) as c:
        await c.write_gatt_char(CHAR, pkt, response=False)
        await asyncio.sleep(0.3)
    print(f"ok  {dev.address} {dev.name}")


async def main():
    p = argparse.ArgumentParser()
    p.add_argument("-d", "--device", default="all")
    p.add_argument("cmd", choices=["scan", "on", "off", "brightness", "color"])
    p.add_argument("arg", nargs="?")
    a = p.parse_args()

    devs = await find(a.device)
    if not devs:
        raise SystemExit("no matching Govee devices found")
    if a.cmd == "scan":
        for d in devs:
            print(d.address, d.name)
        returnI
    if a.cmd == "on":
        pkt = packet(0x01, b"\x01")
    elif a.cmd == "off":
        pkt = packet(0x01, b"\x00")
    elif a.cmd == "brightness":
        pkt = packet(0x04, bytes([round(int(a.arg) * 255 / 100)]))
    else:
        r, g, b = bytes.fromhex(a.arg)
        pkt = packet(0x05, bytes([0x02, r, g, b]))
    for d in devs:  # BLE links are one-at-a-time; go sequentially
        try:
            await send(d, pkt)
        except Exception as e:
            print(f"ERR {d.address}: {e}")


asyncio.run(main())
