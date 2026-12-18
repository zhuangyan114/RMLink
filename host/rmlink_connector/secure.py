"""RML2. Pin the device before releasing a credential. Never downgrade a pin."""
import asyncio
import base64
import contextlib
import ctypes
import hashlib
import hmac
import os
import secrets
import ssl


def modern(version):
    try:
        return tuple(map(int, version.split('.')[:3])) >= (0, 4, 0)
    except (TypeError, AttributeError, ValueError):
        return False


def protect(data, decrypt=False):
    """DPAPI with the interactive Windows user's key, with no UI or machine scope."""
    if os.name != 'nt':
        raise OSError('安全授权需要 Windows DPAPI')
    class Blob(ctypes.Structure):
        _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.c_void_p)]
    buffer = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.addressof(buffer))
    dst = Blob()
    fn = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise OSError('无法访问此 Windows 用户的授权凭据，请重新配对')
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.memset(dst.data, 0, dst.size)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def new_credential(key, pin, token):
    protected = protect(bytes.fromhex(key) + pin + token)
    return dict(pin=pin.hex(), peer=hashlib.sha256(token).hexdigest()[:16],
                protected=base64.b64encode(protected).decode('ascii'))


def secret(key, credential):
    raw = protect(base64.b64decode(credential['protected'], validate=True), True)
    expected = bytes.fromhex(key + credential['pin'])
    if len(raw) != 70 or not hmac.compare_digest(raw[:38], expected):
        raise ConnectionError('设备授权凭据损坏，需重新配对')
    return raw[38:]


def context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers('ECDHE-ECDSA-AES128-GCM-SHA256')
    ctx.options |= ssl.OP_NO_TICKET | ssl.OP_NO_RENEGOTIATION
    # Self-signed probe identities use exact DER pins, independent of DNS and RTC.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def check_pin(ssl_object, pin):
    digest = hashlib.sha256(ssl_object.getpeercert(binary_form=True)).digest()
    if pin is not None and not hmac.compare_digest(digest.hex(), pin):
        raise ConnectionError('RMLink 设备证书不匹配，停止连接，请通过 USB 核实身份')
    return digest


async def close(writer):
    writer.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), 0.5)


async def open_tls(host, port, pin=None):
    reader, writer = await asyncio.wait_for(asyncio.open_connection(
        host, port, ssl=context(), server_hostname='', ssl_handshake_timeout=4,
        ssl_shutdown_timeout=1), 5)
    try:
        digest = check_pin(writer.get_extra_info('ssl_object'), pin)
        return reader, writer, digest
    except BaseException:
        await close(writer)
        raise


def public_alias(data):
    name = data.decode('utf-8')
    if len(name) > 32 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in name):
        raise ValueError('设备别名格式错误')
    return name


async def hello(reader, expected=None):
    data = await asyncio.wait_for(reader.readexactly(15), 2)
    key = data[4:10].hex()
    if data[:4] != b'RML2' or (expected and key != expected) or data[14] > 128 or data[13] > 2:
        raise ConnectionError('RMLink 设备身份或握手版本不匹配')
    alias = public_alias(await asyncio.wait_for(reader.readexactly(data[14]), 2))
    return dict(device_id=key, firmware='.'.join(map(str, data[10:13])),
                advertised_alias=alias, availability=('idle','connected','busy')[data[13]])


async def reply(reader, expected=b'K', timeout=4):
    code = await asyncio.wait_for(reader.readexactly(1), timeout)
    if code != expected:
        raise ConnectionError({b'B':'设备被其他电脑占用，空闲时可手动接管',
                               b'F':'授权已满，请通过 USB 清理授权',
                               b'D':'设备拒绝授权，请重新配对或通过 USB 登记'}.get(code,'RMLink 握手失败'))


async def connect(host, port, key, credential, takeover=False):
    reader, writer, _ = await open_tls(host, port, credential['pin'])
    try:
        await hello(reader, key)
        writer.write((b'T' if takeover else b'A') + secret(key, credential))
        await writer.drain()
        await reply(reader)
        return reader, writer
    except BaseException:
        await close(writer)
        raise


async def start_pair(device, pin=None, existing=None):
    reader, writer, digest = await open_tls(device.address, device.port, pin)
    try:
        key = device.device_id
        await hello(reader, key)
        binding = writer.get_extra_info('ssl_object').get_channel_binding('tls-unique')
        if not binding or len(binding) != 12:
            raise ConnectionError('无法核对配对连接')
        nonce, token = secrets.token_bytes(32), secrets.token_bytes(32)
        # Re-enrolling this Windows user must not consume another peer slot.
        # Reuse only after the pinned certificate and full MAC have matched.
        if existing and pin and pin == existing.get('pin'):
            with contextlib.suppress(OSError, ValueError, KeyError):
                token = secret(key, existing)
        credential = new_credential(key, digest, token)
        verifier = hashlib.sha256(token).digest()
        commitment = hashlib.sha256(binding + digest + bytes.fromhex(key) + verifier + nonce).digest()
        writer.write(b'P' + verifier + commitment)
        await writer.drain()
        await reply(reader, b'N')
        salt = await asyncio.wait_for(reader.readexactly(32), 3)
        writer.write(nonce)
        await writer.drain()
        await reply(reader, b'W')
        sas = hashlib.sha256(commitment + salt + nonce).digest()
        value = int.from_bytes(sas[:3], 'little')
        colors = ['红绿蓝黄'[(value >> (2*i)) & 3] for i in range(10)]
        return reader, writer, colors, credential
    except BaseException:
        await close(writer)
        raise
