"""Verify the physical pairing button with an existing USB enrollment."""
import argparse
import asyncio
import json
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'host'))
from rmlink_connector import discovery, secure
from rmlink_connector.local_service import LocalService
from rmlink_connector.state import State


async def show_timer(start):
    while True:
        left = 60 - int(time.monotonic() - start)
        if left <= 0:
            break
        print(f'\r  等待按键确认   剩余 {left:2d} 秒 ', end='', flush=True)
        await asyncio.sleep(1)


async def verify(key, cancel=False):
    service = LocalService()
    row = next((d for d in service.status()['devices'] if d['device_id'] == key), None)
    if (not row or row.get('active_transport') != 'usb' or row.get('owner')
            or row.get('network_trial') or (row.get('board_link') or {}).get('busy_flags')):
        raise ValueError('请先用新版服务通过 USB 连接空闲的探针')
    credential = State(create=False).data.get('credentials', {}).get(key)
    path = '/v1/devices/' + key
    before = service.request('GET', path + '/peers')
    if not credential or credential['peer'] not in before['peers']:
        raise ValueError('请先完成本机 USB 授权')
    # Validate the local record before asking the board to light up.
    secure.secret(key, credential)
    net = service.request('GET', path + '/wifi')
    if not net.get('wifi_enabled', True):
        raise ValueError('板端 Wi-Fi 已关闭，请在控制台开启后再试')
    if not net['connected']:
        raise ValueError('请先给探针配网')
    dev = await discovery.by_address(net['ip'], {key: credential})
    if dev.device_id != key:
        raise ValueError('局域网设备与 USB 探针编号不一致')
    reader, writer, colors, reuse = await secure.start_pair(dev, credential['pin'], credential)
    started = time.monotonic()
    try:
        if reuse['peer'] != credential['peer']:
            raise ValueError('不能复用现有授权，已停止')
        if cancel:
            outcome = 'cancelled'
        else:
            print(f'\n  {key}  {dev.address}\n\n  ' + '  '.join(colors), flush=True)
            print('\n  从长停顿后核对完整灯序，一致时短按一次。长按两秒可拒绝。\n', flush=True)
            timer = asyncio.create_task(show_timer(started))
            try:
                await secure.reply(reader, timeout=63)
                outcome = 'confirmed'
            except (OSError, asyncio.IncompleteReadError):
                outcome = 'unconfirmed'
            finally:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)
                print()
    finally:
        await secure.close(writer)
    elapsed = round(time.monotonic() - started, 2)
    await asyncio.sleep(0.6)
    if service.request('GET', path + '/peers') != before:
        raise RuntimeError('授权列表发生变化，请在设备管理中核实')
    _, writer = await secure.connect(dev.address, dev.port, key, credential)
    await secure.close(writer)
    return dict(device_id=key, result=outcome, duration_s=elapsed, peers_unchanged=True,
                reconnect=True, firmware=dev.firmware)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--device', required=True, help='已通过 USB 授权的完整设备编号')
    parser.add_argument('--cancel', action='store_true', help='只验证申请、取消和重连')
    parser.add_argument('--interactive', action='store_true', help='按回车后开始，保留验证结果窗口')
    args = parser.parse_args()
    key = args.device.lower()
    if not re.fullmatch('[0-9a-f]{12}', key):
        parser.error('需要 12 位十六进制设备编号')
    if args.interactive:
        if sys.platform == 'win32':
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW('RMLink 0.4.0  |  无线配对按键验证  |  ' + key)
        print(f'\n  RMLink 0.4.0    无线配对按键验证    {key}\n')
        print('  请保留 USB 连接，先找到板上的 RGB 灯和用户按键。')
        print('  本次复用本机授权，验证结束后将检查无线重连。')
        input('\n  准备好后按 Enter 开始 60 秒核对，按 Ctrl+C 退出。')
    try:
        result = asyncio.run(verify(key, args.cancel))
    except (ValueError, RuntimeError, OSError, asyncio.IncompleteReadError) as exc:
        print(f'\n  未完成验证  {exc}')
        if args.interactive:
            input('\n  按 Enter 退出。')
        return 2
    folder = ROOT / 'artifacts' / 'hardware' / ('lan040-' + key)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'button-{time.time_ns()}.json'
    path.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(result['result'], path)
    if args.interactive:
        print('\n  ' + {'confirmed': '已收到按键确认，无线重连成功。',
                        'unconfirmed': '未收到按键确认，原有授权可正常重连。',
                        'cancelled': '已取消，原有授权可正常重连。'}[result['result']])
        input('\n  按 Enter 退出。')
    return int(result['result'] == 'unconfirmed')


if __name__ == '__main__':
    sys.exit(main())
