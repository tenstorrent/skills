# Blackhole Galaxy: reset, recovery and parts

General device recovery is tt-buddy's (`skills/run/recovery.md`); this adds the Galaxy practice.

## Reset

- The reset is `tt-smi -glx_reset`. Never run `tt-smi -r` on a Blackhole Galaxy: it drops chips.
- Reset before and after every device run of yours, but not while a tenant or someone else's job
  is on the box: its owner decides.
- After it, rescan the PCIe root ports and recount the chips by BDF and tray (`lspci -d 1e52:`).
- Its IPMI step needs root or a NOPASSWD sudo rule for its exact commands; the rescan needs root.
  Granted rules cover those commands and the diagnostics `dmesg -T`, `journalctl -k -b` and
  `lspci -d 1e52:`; on some hosts also `tt-smi` and `ipmitool`.
- Check with `sudo -n -l`, never `sudo -n true`: a rule covers named commands only.
- Where the reset cannot run, run no other reset and say so plainly.

## What stops a reset, power cycle, run or install

- A hold, allowlist or other rule the user set (in the charter), a held lock, a paused project,
  the spend cap, or a live tenant or someone else's job on that same box.
- Not a label, a neighbouring host or a site's habits: resets and single-host power cycles do not
  affect other hosts. Only a quad serving a quad-wide workload goes down and up as a quad.

## A tray that dropped

1. Try `tt-smi -glx_reset` first.
2. Then the single-host BMC power cycle, op 0x3 only: op 0x0 also resets the PCIe retimers that
   carry NVMe. On a host with a live tenant, the tenant's owner decides.

- BMC access is otherwise reads only. Never run the vendor `agera2-app` tool.
- Tray temperature readings right after a power loss are junk: count only readings taken at
  least one poll after it.
- A cable short keeps a tray off from power-on; a bus bar drops it under load.

## Tenants

- A tenant is an open `/dev/tenstorrent` handle or a tenant process or container. A
  fabric-manager agent or a DRA driver is plumbing, not a tenant.
- Idle Blackhole chips draw about 50-77 W, so power draw alone shows no tenant.
- On a box a tenant uses, only reads that open no device may run (listing `/dev/tenstorrent`,
  logs, sysfs, `lspci`). Opening a handle, a reset or a driver reload waits for the tenant's owner.

## Parts (Quanta S7TK, 6U)

Name parts only as below (and the fans), in a diagnosis, a repair step or a post.

| Part | Count | Notes |
|---|---|---|
| Tray (UBB) | 4 | 8 chips, 1 CPLD, 14 QSFP-DD ports; trays 1-4 sit on PCIe buses `0x`, `4x`, `cx`, `8x` |
| Cable cartridge (CC) | 1 | per tray 4 ExaMAX connectors: 3 tray-to-tray Ethernet, 1 PCIe; no power |
| Motherboard (MB) module | 1 | AMD SP5 CPU, AST2600 BMC |
| PDB (power distribution board) | 1 | holds the PCIe retimers and the 8 DC-DC modules (U1-U8) |
| PSU | 4 | 4 kW, 54 V out, IEC C20 inlet, 3+1 redundant |
| Bus bars | 1 set of two | 12 V from the PDB to the trays |

- There is no CC or bus bar per tray or slot. Say "MB module", not "head node". "Linking board"
  is a Wormhole term, never a Galaxy one.
- The CC has no direct tray 1-tray 4 or tray 2-tray 3 links; QSFP cables add links. Sideband or
  management signals on it are not documented: assume none.
- PCIe: every chip has its own link and root port. Per tray one chip runs at x8 and seven at x1
  (4 and 28 per box). Rev A/B boxes run Gen4, Rev C Gen5. Path: CPU root port (MB module) -> MB
  trace -> retimer on the PDB -> the CC -> chip.
- The retimers (firmware 2.13.27 and 2.13.28 seen in the field) are replaced only with the PDB.
  Never name a "retimer cable", a separate retimer part, or an MB-to-PDB PCIe cable (none is
  confirmed).
- Known Gen5 issue: an extra AC coupling capacitor on the MB's CPU TX -> retimer RX trace can
  wedge Gen5 links after a reset; Gen4 does not reproduce it. The fix is an MB rework, so Gen5
  link drops right after a reset point at the MB module, not the tray or the CC.
- Power path: PSUs -> PDB -> DC-DC modules -> bus bars -> each tray's hot-swap controllers (HSC,
  MP5990) -> chips.
- The DC-DC modules are the specification's "54V power module" or "brick", part of the PDB; BMC
  sensors `TEMP_PWRBRK0`-`TEMP_PWRBRK7` read them (upper-critical 90 C). Say "the PDB's 54-to-12 V
  DC-DC modules (power bricks)".
- Maximum draw per the public guide: 14.2 kW. A C20 inlet at 16 A/230 V caps a PSU at 3.68 kW input.
