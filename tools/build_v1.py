#!/usr/bin/env python3
"""Builds v1 ISO (vanilla + flawe + bugfix + qol) from Flawe battle v1 base and EU source-built battle overlays."""

import hashlib
import math
import os
import re
import shutil
import struct
import sys
from pathlib import Path

import patch_disc


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build" / "eu"
DISC_DIR = BUILD / "disc"
BASE = DISC_DIR / ".bin"
OUTPUT = DISC_DIR / "dw2003-yandika-v1.bin"
CUE = DISC_DIR / "dw2003-yandika-v1.cue"
OVERLAYS = BUILD / "AAA" / "PRO"
FIGHTSTG_MAP = BUILD / "fightstg.map"
WFIGHTMN_MAP = BUILD / "wfightmn.map"
FIGHTSTG_VRAM = 0x80082CB0
WFIGHTMN_VRAM = 0x800A5DE0
FIGHTSTG2_LBA = 276977
FIGHTSTG2_SECTORS = 70
PRESERVED_EXTENTS = ((276901, 55), (276956, 21))
EXPECTED_BASE_SHA1 = "2f5c0f0622eeb1dd5fc446af41b0c6be940f7718"


def sha1(path):
    digest = hashlib.sha1()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def map_symbol(path, name):
    text = path.read_text()
    matches = re.findall(
        r"^\s*(0x[0-9a-fA-F]+)\s+"
        + re.escape(name)
        + r"(?:\s*=\s*0x[0-9a-fA-F]+)?\s*$",
        text,
        re.M,
    )
    addresses = {int(address, 16) for address in matches}
    if len(addresses) != 1:
        raise ValueError(f"{name}: expected one address in {path}, found {sorted(addresses)}")
    return addresses.pop()


def read_word(data, offset):
    return struct.unpack_from("<I", data, offset)[0]


def write_word(data, offset, value):
    struct.pack_into("<I", data, offset, value)


def overlay_offset(address, base, data, description):
    offset = address - base
    if offset < 0 or offset + 4 > len(data) or offset & 3:
        raise ValueError(f"{description}: address {address:#x} is outside the overlay")
    return offset


def assert_jal(data, address, base, target, description):
    offset = overlay_offset(address, base, data, description)
    instruction = read_word(data, offset)
    if instruction >> 26 != 3:
        raise ValueError(f"{description}: expected JAL at {address:#x}, found {instruction:#010x}")
    actual_target = ((address + 4) & 0xF0000000) | ((instruction & 0x03FFFFFF) << 2)
    if actual_target != target:
        raise ValueError(f"{description}: JAL target {actual_target:#x}, expected {target:#x}")


def patch_word(data, address, base, expected, replacement, description):
    offset = overlay_offset(address, base, data, description)
    actual = read_word(data, offset)
    if actual != expected:
        raise ValueError(f"{description}: expected {expected:#010x} at {address:#x}, found {actual:#010x}")
    write_word(data, offset, replacement)


def directory_records(image):
    def data_sector(lba):
        image.seek(lba * patch_disc.SECTOR + patch_disc.USER_DATA)
        return image.read(patch_disc.DATA_SIZE)

    pvd = data_sector(16)
    table_size = struct.unpack_from("<I", pvd, 132)[0]
    table_lba = struct.unpack_from("<I", pvd, 140)[0]
    table = b"".join(
        data_sector(table_lba + index)
        for index in range((table_size + patch_disc.DATA_SIZE - 1) // patch_disc.DATA_SIZE)
    )[:table_size]

    directories = []
    offset = 0
    while offset < len(table):
        name_length = table[offset]
        extent = struct.unpack_from("<I", table, offset + 2)[0]
        parent = struct.unpack_from("<H", table, offset + 6)[0]
        name = table[offset + 8 : offset + 8 + name_length].decode("ascii")
        directories.append((name, extent, parent))
        offset += 8 + name_length + (name_length & 1)

    def directory_path(index):
        name, _, parent = directories[index]
        return "" if index == 0 else os.path.join(directory_path(parent - 1), name)

    records = {}
    for index, (_, extent, _) in enumerate(directories):
        size = struct.unpack_from("<I", data_sector(extent), 10)[0]
        content = b"".join(
            data_sector(extent + sector)
            for sector in range((size + patch_disc.DATA_SIZE - 1) // patch_disc.DATA_SIZE)
        )[:size]
        offset = 0
        while offset < len(content):
            record_length = content[offset]
            if record_length == 0:
                offset = (offset // patch_disc.DATA_SIZE + 1) * patch_disc.DATA_SIZE
                continue
            record = content[offset : offset + record_length]
            name_length = record[32]
            name = record[33 : 33 + name_length]
            if not record[25] & 2 and name not in (b"\x00", b"\x01"):
                path = os.path.join(directory_path(index), name.decode("ascii").split(";")[0])
                records[path] = (
                    extent + offset // patch_disc.DATA_SIZE,
                    patch_disc.USER_DATA + offset % patch_disc.DATA_SIZE,
                    record_length,
                    struct.unpack_from("<I", record, 2)[0],
                    struct.unpack_from("<I", record, 10)[0],
                )
            offset += record_length
    return records


def update_directory_record(image, record, new_size):
    lba, offset, record_length, _, _ = record
    if record_length < 18:
        raise ValueError("ISO directory record is too short to update")
    image.seek(lba * patch_disc.SECTOR)
    sector = bytearray(image.read(patch_disc.SECTOR))
    struct.pack_into("<I", sector, offset + 10, new_size)
    struct.pack_into(">I", sector, offset + 14, new_size)
    patch_disc.encode(sector)
    image.seek(lba * patch_disc.SECTOR)
    image.write(sector)


def write_allocated_file(image, lba, sectors, data, description):
    capacity = sectors * patch_disc.DATA_SIZE
    if len(data) > capacity:
        raise ValueError(f"{description}: {len(data):#x} bytes exceeds {capacity:#x}-byte allocation")
    padded = data.ljust(capacity, b"\x00")
    for index in range(sectors):
        image.seek((lba + index) * patch_disc.SECTOR)
        sector = bytearray(image.read(patch_disc.SECTOR))
        if sector[patch_disc.SUBMODE] & patch_disc.SUBMODE_FORM2:
            raise ValueError(f"{description}: sector {lba + index} is not Mode 2 Form 1")
        start = index * patch_disc.DATA_SIZE
        sector[patch_disc.USER_DATA : patch_disc.USER_DATA + patch_disc.DATA_SIZE] = padded[
            start : start + patch_disc.DATA_SIZE
        ]
        patch_disc.encode(sector)
        image.seek((lba + index) * patch_disc.SECTOR)
        image.write(sector)


def patch_fightstg():
    fightstg = bytearray((OVERLAYS / "FIGHTSTG.PRO").read_bytes())
    fightstg_map = FIGHTSTG_MAP
    create_message = map_symbol(fightstg_map, "FIGHTSTG_createMessage")
    hook = map_symbol(fightstg_map, "FIGHTSTG_spawnBattleMessageTaskHook")
    first_tech = map_symbol(fightstg_map, "FIGHTSTG_updateFirstTech")
    tech_action = map_symbol(fightstg_map, "FIGHTSTG_updateTechAction")
    item = map_symbol(fightstg_map, "FIGHTSTG_updateItem")

    if (create_message + 4) & 0xF0000000 != hook & 0xF0000000:
        raise ValueError("message hook is outside the J instruction region")
    entry_offset = overlay_offset(create_message, FIGHTSTG_VRAM, fightstg, "message hook")
    if read_word(fightstg, entry_offset) != 0x27BDFFE8:
        raise ValueError("FIGHTSTG_createMessage no longer has the expected entry prologue")
    if read_word(fightstg, entry_offset + 4) != 0x3C04800A:
        raise ValueError("FIGHTSTG_createMessage delay-slot replacement is unexpected")
    jump = 0x08000000 | ((hook >> 2) & 0x03FFFFFF)
    write_word(fightstg, entry_offset, jump)
    write_word(fightstg, entry_offset + 4, 0x03E02021)  # move a0, ra

    assert_jal(fightstg, first_tech + 0x164, FIGHTSTG_VRAM, create_message, "first-tech message")
    assert_jal(fightstg, tech_action + 0xAC, FIGHTSTG_VRAM, create_message, "tech-action message")
    assert_jal(fightstg, item + 0x5C, FIGHTSTG_VRAM, create_message, "item message")
    for function, offset, replacement, label in (
        (tech_action, 0xA8, 0x00E06821, "save a3 before tech message"),
        (tech_action, 0xB0, 0x01A03021, "restore a2 for tech message"),
    ):
        patch_word(
            fightstg,
            function + offset,
            FIGHTSTG_VRAM,
            0,
            replacement,
            label,
        )

    wfightmn = (OVERLAYS / "WFIGHTMN.PRO").read_bytes()
    wfightmn_create_message = map_symbol(WFIGHTMN_MAP, "FIGHTSTG_createMessage")
    for return_address in (0x800A7930, 0x800A7AA8, 0x800A7684, 0x800A8FFC, 0x800A921C):
        assert_jal(
            wfightmn,
            return_address - 8,
            WFIGHTMN_VRAM,
            wfightmn_create_message,
            f"Flawe message caller {return_address:#x}",
        )
    return bytes(fightstg)


def verify_sectors(image, lba, sectors, expected, description):
    padded = expected.ljust(sectors * patch_disc.DATA_SIZE, b"\x00")
    for index in range(sectors):
        image.seek((lba + index) * patch_disc.SECTOR)
        sector = bytearray(image.read(patch_disc.SECTOR))
        if sector[patch_disc.USER_DATA : patch_disc.USER_DATA + patch_disc.DATA_SIZE] != padded[
            index * patch_disc.DATA_SIZE : (index + 1) * patch_disc.DATA_SIZE
        ]:
            raise ValueError(f"{description}: sector {lba + index} payload mismatch")
        encoded = bytearray(sector)
        patch_disc.encode(encoded)
        if encoded != sector:
            raise ValueError(f"{description}: invalid EDC/ECC in sector {lba + index}")


def build():
    if not BASE.is_file():
        raise FileNotFoundError(BASE)
    if sha1(BASE) != EXPECTED_BASE_SHA1:
        raise ValueError("base ISO hash changed; refusing to build on an unexpected ISO")
    if OUTPUT.exists() or CUE.exists():
        raise FileExistsError("v1 output already exists; refusing to overwrite it")

    fightstg = patch_fightstg()
    wfightmn = (OVERLAYS / "WFIGHTMN.PRO").read_bytes()
    stfgtrep = (OVERLAYS / "STFGTREP.PRO").read_bytes()

    with BASE.open("rb") as base_stream:
        files = patch_disc.files(base_stream)
        records = directory_records(base_stream)
        base_stream.seek(0)
        image_size = os.fstat(base_stream.fileno()).st_size
        preserved_extents = []
        for lba, sectors in PRESERVED_EXTENTS:
            base_stream.seek(lba * patch_disc.SECTOR)
            preserved_extents.append((lba, sectors, base_stream.read(sectors * patch_disc.SECTOR)))
        sles_lba, sles_length = files["SLES_039.36"]
        base_stream.seek(sles_lba * patch_disc.SECTOR + patch_disc.USER_DATA)
        sles = base_stream.read(sles_length)

    for extended_lba in (276901, 276956, FIGHTSTG2_LBA):
        if struct.pack("<I", extended_lba) not in sles:
            raise ValueError(f"base SLES does not reference expected extended LBA {extended_lba}")
    if (FIGHTSTG2_LBA + FIGHTSTG2_SECTORS) * patch_disc.SECTOR > image_size:
        raise ValueError("FIGHTSTG2 sector allocation extends beyond the disc image")

    replacements = (
        ("AAA/PRO/WFIGHTMN.PRO", wfightmn),
        ("AAA/PRO/STFGTREP.PRO", stfgtrep),
    )
    plans = []
    for name, data in replacements:
        if name not in files or name not in records:
            raise ValueError(f"missing ISO file record for {name}")
        lba, old_length = files[name]
        sectors = math.ceil(old_length / patch_disc.DATA_SIZE)
        if math.ceil(len(data) / patch_disc.DATA_SIZE) != sectors:
            raise ValueError(
                f"{name}: rebuilt file needs a different number of sectors "
                f"({len(data):#x} bytes versus {old_length:#x} on the ISO)"
            )
        plans.append((name, lba, sectors, data, records[name]))

    temporary = OUTPUT.with_suffix(OUTPUT.suffix + ".tmp")
    try:
        shutil.copyfile(BASE, temporary)
        with temporary.open("r+b") as image:
            write_allocated_file(image, FIGHTSTG2_LBA, FIGHTSTG2_SECTORS, fightstg, "FIGHTSTG2.PRO")
            for name, lba, sectors, data, record in plans:
                write_allocated_file(image, lba, sectors, data, name)
                update_directory_record(image, record, len(data))

            verify_sectors(image, FIGHTSTG2_LBA, FIGHTSTG2_SECTORS, fightstg, "FIGHTSTG2.PRO")
            for name, lba, sectors, data, _ in plans:
                verify_sectors(image, lba, sectors, data, name)
            for lba, sectors, expected in preserved_extents:
                image.seek(lba * patch_disc.SECTOR)
                if image.read(sectors * patch_disc.SECTOR) != expected:
                    raise ValueError(f"base Flawe extent at LBA {lba} changed")

            updated_files = patch_disc.files(image)
            for name, _, _, data, _ in plans:
                if updated_files[name][1] != len(data):
                    raise ValueError(f"{name}: ISO directory length did not update")
        temporary.replace(OUTPUT)
        CUE.write_text(
            f'FILE "{OUTPUT.name}" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n'
        )
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise

    print(f"Built {OUTPUT}")
    print(f"SHA-1: {sha1(OUTPUT)}")


if __name__ == "__main__":
    try:
        build()
    except (FileNotFoundError, FileExistsError, ValueError) as error:
        sys.exit(str(error))
