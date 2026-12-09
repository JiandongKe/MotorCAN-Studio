"""Program the motor-control application through the resident PCAN bootloader."""

import argparse
import binascii
from dataclasses import dataclass
from pathlib import Path
import sys
from time import monotonic
from zlib import crc32

from motorcan.protocol import Frame
from motorcan.wire import (
    APP_ENTER, APP_ENTER_ID, BITRATE as BOOT_BITRATE, BOOT_BEGIN as BEGIN,
    BOOT_DATA as DATA, BOOT_FINISH as FINISH, BOOT_INFO as INFO, BOOT_MAGIC as PROTOCOL_MAGIC,
    BOOT_REQUEST as REQUEST_ID, BOOT_RESET as BOOT, BOOT_RESPONSE as RESPONSE_ID,
)


APP_START = 0x00120000
APP_END = 0x00140000
TARGET_CHIP = "TMS320F280039C"
PROGRAM_GRANULE = 16
DATA_BYTES = 4

BOOT_WAIT_SECONDS = 20
APP_ENTER_ATTEMPTS = 3
APP_ENTER_INTERVAL = 1.5
COMMAND_NAMES = {INFO: "INFO", BEGIN: "BEGIN", DATA: "DATA", FINISH: "FINISH", BOOT: "BOOT"}
STATUS_NAMES = {
    1: "命令或帧格式错误",
    2: "升级状态或序号不符",
    3: "地址或镜像长度超出范围",
    4: "Flash 操作失败",
    5: "镜像校验失败",
    6: "应用镜像无效",
}


def load_hex_image(path):
    """Load a C28x Intel HEX into a Flash-aligned image in CAN wire order."""
    capacity = APP_END - APP_START
    image = bytearray(b"\xff" * capacity)
    present = bytearray(capacity)
    base = 0
    image_end = 0
    saw_eof = False
    with path.open(encoding="utf-8-sig") as stream:
        for line_number, line in enumerate(stream, 1):
            line = line.strip()
            if not line:
                continue
            if saw_eof:
                raise ValueError(f"HEX 第 {line_number} 行出现在 EOF 之后")
            if not line.startswith(":"):
                raise ValueError(f"HEX 第 {line_number} 行缺少记录起始符")
            try:
                record = binascii.unhexlify(line[1:])
            except (ValueError, binascii.Error) as error:
                raise ValueError(f"HEX 第 {line_number} 行含无效的十六进制数据") from error
            if len(record) < 5 or len(record) != record[0] + 5 or sum(record) & 0xFF:
                raise ValueError(f"HEX 第 {line_number} 行的记录长度或校验和错误")
            size = record[0]
            offset = int.from_bytes(record[1:3], "big")
            kind = record[3]
            data = record[4:-1]
            if kind == 0:
                if size == 0:
                    continue
                address = base + offset
                if offset + size > 0x10000 or address < APP_START or address + size > APP_END:
                    raise ValueError(
                        f"HEX 第 {line_number} 行的字节地址 0x{address:08X} 超出 Bank 1 应用区"
                        f" 0x{APP_START:08X}～0x{APP_END - 1:08X}"
                    )
                start = address - APP_START
                for index, byte in enumerate(data, start):
                    if present[index] and image[index] != byte:
                        raise ValueError(f"HEX 第 {line_number} 行在地址 0x{APP_START + index:08X} 有冲突的数据")
                    image[index] = byte
                    present[index] = 1
                image_end = max(image_end, start + size)
                continue

            if offset != 0 or size != {1: 0, 2: 2, 3: 4, 4: 2, 5: 4}.get(kind):
                raise ValueError(f"HEX 第 {line_number} 行的记录类型 0x{kind:02X} 或格式无效")
            if kind == 1:
                saw_eof = True
            elif kind in (2, 4):
                base = int.from_bytes(data, "big") << (4 if kind == 2 else 16)
            # Bootloader always jumps to the linked codestart. The HEX start
            # address records (03 and 05) do not control the jump.

    if not saw_eof:
        raise ValueError("HEX 缺少 EOF 记录")
    if not all(present[:DATA_BYTES]) or image[:DATA_BYTES] == b"\xff" * DATA_BYTES:
        raise ValueError(f"HEX 在字节地址 0x{APP_START:08X} 缺少应用 codestart")
    aligned_size = (image_end + PROGRAM_GRANULE - 1) // PROGRAM_GRANULE * PROGRAM_GRANULE
    return _normalize_c28x_image(image[:aligned_size], present)


def _normalize_c28x_image(image, present):
    # codestart is a two-word C28x LB instruction. hex2000 emits 16-bit
    # ROM words high byte first, while the Bootloader reconstructs them low byte first.
    if present[0::2] != present[1::2]:
        raise ValueError("HEX 含不完整的 C28x 16 位字")
    for order in ("little", "big"):
        opcode = int.from_bytes(image[:2], order)
        if opcode & 0xFFC0 != 0x0040:
            continue
        target = ((opcode & 0x003F) << 16) | int.from_bytes(image[2:4], order)
        offset = 2 * target - APP_START
        if not DATA_BYTES <= offset <= len(image) - 2 or not all(present[offset:offset + 2]):
            continue
        if order == "big":
            image[0::2], image[1::2] = image[1::2], image[0::2]
        return bytes(image)
    raise ValueError("HEX 的应用 codestart 不是跳转到有效镜像地址的 C28x LB 指令")


def exchange(transport, opcode, sequence, payload, *, timeout=1.0, retries=2):
    key = bytes((opcode,)) + sequence.to_bytes(2, "little")
    if isinstance(payload, int):
        payload = payload.to_bytes(DATA_BYTES, "little")
    request = Frame(0, REQUEST_ID, False, 8, key + b"\x00" + payload, "TX")
    for _ in range(retries + 1):
        transport.send(request)
        deadline = monotonic() + timeout
        while (remaining := deadline - monotonic()) > 0:
            reply = transport.recv(remaining)
            if reply is None:
                break
            if (reply.key != (RESPONSE_ID, False) or not reply.valid_data or reply.dlc != 8
                    or reply.direction != "RX" or reply.data[:3] != key):
                continue
            status = reply.data[3]
            detail = int.from_bytes(reply.data[4:8], "little")
            if status != 0:
                reason = STATUS_NAMES.get(status, "未知状态")
                raise RuntimeError(
                    f"{COMMAND_NAMES[opcode]} 序号 {sequence} 被拒绝，{reason}"
                    f"（状态 {status}，详情 0x{detail:08X}）"
                )
            return detail
    raise TimeoutError(f"等待 {COMMAND_NAMES[opcode]} 序号 {sequence} 应答超时")


def _report_cli(message, _percent):
    print(message, flush=True)


def wait_for_bootloader(transport, seconds, *, report=_report_cli):
    report("正在查找 Bootloader。", None)
    enter_frame = Frame(0, APP_ENTER_ID, False, 8,
                        bytes((APP_ENTER, 0, 0, 0)) + PROTOCOL_MAGIC.to_bytes(4, "little"), "TX")
    next_enter = monotonic()
    deadline = next_enter + seconds
    enter_attempts = 0
    while (remaining := deadline - monotonic()) > 0:
        try:
            signature = exchange(transport, INFO, 0, 0, timeout=min(remaining, 0.3), retries=0)
        except TimeoutError:
            now = monotonic()
            if next_enter <= now < deadline and enter_attempts < APP_ENTER_ATTEMPTS:
                transport.send(enter_frame)
                enter_attempts += 1
                next_enter = now + APP_ENTER_INTERVAL
                if enter_attempts == 1:
                    report("已发送自动升级请求，正在等待 Bootloader。旧版应用可在等待期间手动复位。", None)
            continue
        if signature != PROTOCOL_MAGIC:
            raise RuntimeError(f"Bootloader 协议标识不匹配，收到 0x{signature:08X}")
        return
    raise TimeoutError("未收到 Bootloader 应答。请检查 PCAN 通道、波特率和板卡电源。"
                       "旧版应用需在重新点击烧录后手动复位一次。")


class BootloaderDiscoveryError(RuntimeError):
    """Bootloader was not identified, so BEGIN was never sent."""


class BootRestartError(RuntimeError):
    """Flash was committed and verified, but the reset acknowledgment was not received."""


@dataclass(frozen=True, slots=True)
class FlashProgress:
    message: str
    stage: int | None = None
    sent: int | None = None
    total: int | None = None
    crc: int | None = None
    tone: str = "text"
    log: bool = True


def flash_image(transport, image, checksum, wait, *, report=_report_cli, update=None):
    # 界面只消费协议节点和已确认字节数，CLI 继续使用原来的文本进度。
    def publish(message, percent=None, **fields):
        if report is not None:
            report(message, percent)
        if update is not None:
            update(FlashProgress(message, **fields))

    try:
        wait_for_bootloader(transport, wait, report=lambda message, percent: publish(
            message, percent, stage=2, tone="warning" if message.startswith("已发送") else "text"))
    except Exception as error:
        raise BootloaderDiscoveryError(f"{str(error).rstrip('。')}。本次未发送应用区擦除命令。") from error
    publish("Bootloader 已连接，正在准备 Flash 应用区。", stage=3, tone="success")
    exchange(transport, BEGIN, 0, len(image), timeout=30.0)
    progress = 0
    sent = 0
    publish("Flash 应用区准备完成，开始传输应用镜像。", 10, stage=4, sent=0, total=len(image), tone="success")
    try:
        for sequence, offset in enumerate(range(0, len(image), DATA_BYTES)):
            end = offset + DATA_BYTES
            accepted = exchange(transport, DATA, sequence, image[offset:end])
            if accepted != end:
                raise RuntimeError(f"DATA 序号 {sequence} 的累计接收量为 {accepted}，预期 {end}")
            sent = end
            percent = sent * 100 // len(image)
            if percent >= progress + 5 or sent == len(image):
                progress = percent
                publish(f"已传输 {sent}/{len(image)} 字节（{percent}%）", 10 + percent * 75 // 100,
                        sent=sent, log=False)
    except Exception:
        if update is not None:
            update(FlashProgress("镜像传输未完成。", sent=sent, log=False))
        raise

    publish("镜像传输完成，正在校验 Flash CRC32 并提交镜像。", 90, stage=5)
    verified = exchange(transport, FINISH, len(image) // DATA_BYTES, checksum, timeout=15.0)
    if verified != checksum:
        raise RuntimeError(f"设备返回的 CRC32 为 0x{verified:08X}，预期 0x{checksum:08X}")
    publish(f"Flash CRC32 校验通过：0x{verified:08X}。", 97, stage=6, crc=verified, tone="success")
    publish("镜像提交已应答，正在请求重启。", 97, stage=7, tone="success")
    try:
        exchange(transport, BOOT, 0, 0)
    except TimeoutError as error:
        raise BootRestartError("Flash 已校验通过，但未收到重启应答。可手动复位板卡。") from error


def run_pcan(args, image, checksum):
    packages = Path(__file__).resolve().with_name(".packages")
    if packages.is_dir():
        sys.path.insert(0, str(packages))
    try:
        import can
    except ImportError as error:
        raise RuntimeError("缺少 python-can。请安装上位机依赖后重试。") from error
    from motorcan.transport import PcanTransport

    try:
        transport = PcanTransport(args.channel, args.bitrate)
        try:
            flash_image(transport, image, checksum, args.wait)
        finally:
            transport.close()
    except can.CanError as error:
        raise RuntimeError(f"PCAN 通信错误，请检查通道是否被占用及板卡连接。{error}") from error


def main(argv=None):
    parser = argparse.ArgumentParser(description="通过经典 CAN 烧录电机应用 Intel HEX。")
    parser.add_argument("hex", type=Path, help="CCS 导出的字节地址 Intel HEX 文件")
    parser.add_argument("--channel", default="PCAN_USBBUS1", help="PCAN 通道（默认 PCAN_USBBUS1）")
    parser.add_argument("--bitrate", type=int, default=BOOT_BITRATE, help="CAN 波特率（默认 %(default)s）")
    parser.add_argument("--wait", type=int, default=BOOT_WAIT_SECONDS,
                        help="等待 Bootloader 应答的秒数（默认 %(default)s）")
    parser.add_argument("--confirm-isolated-stopped", action="store_true",
                        help="确认仅连接匹配的 F280039C 板，电机已停且动力输出已禁止")
    parser.add_argument("--check-only", action="store_true", help="只校验 HEX，不打开 PCAN 或烧录")
    args = parser.parse_args(argv)
    if args.wait <= 0 or args.bitrate <= 0:
        parser.error("--wait 和 --bitrate 必须为正数")

    try:
        image = load_hex_image(args.hex)
        checksum = crc32(image)
        print(f"应用区字节地址 0x{APP_START:08X}，镜像 {len(image)} 字节，CRC32 0x{checksum:08X}", flush=True)
        if args.check_only:
            return 0
        if not args.confirm_isolated_stopped or args.bitrate != BOOT_BITRATE:
            raise ValueError("真实烧录需要确认匹配板卡、单节点隔离和停机禁能，并使用 500 kbit/s。设备身份无法自动验证。")
        print(f"目标 {TARGET_CHIP} / {args.channel} / {args.bitrate} bit/s / {args.hex}", flush=True)
        run_pcan(args, image, checksum)
        print("烧录完成，设备已确认重启命令。应用上线未验证。")
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(f"失败：{error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已中断。可复位板卡后重新烧录。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
