"""Strom weg: Das Dateisystem (ext4) hält sofort an, und alles, was noch nicht auf der Platte steht, ist verloren.

    sudo python3 strom_weg.py /einhaengepunkt [...]

Genau das bleibt nach einem Stromausfall übrig. Danach alle Programme darauf hart beenden, aushängen, wieder einhängen (das Journal
wird nachgespielt) und neu starten. NUR für ein eigenes Abbild, nie für eine Platte, auf der etwas Wichtiges liegt:

    truncate -s 1G ha.img; mkfs.ext4 ha.img; mount -o loop,commit=30 ha.img /mnt/probe        (commit=30 wie Home Assistant OS)
"""
import fcntl
import os
import struct
import sys

EXT4_IOC_SHUTDOWN, OHNE_JOURNAL = 0x8004587D, 2

for ort in sys.argv[1:]:
    if not os.path.realpath(ort).startswith(("/mnt/", "/var/tmp/", "/tmp/")):
        raise SystemExit(f"{ort}: nur für Abbilder unter /mnt, /tmp oder /var/tmp")
    fd = os.open(ort, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.ioctl(fd, EXT4_IOC_SHUTDOWN, struct.pack("I", OHNE_JOURNAL))
    os.close(fd)
