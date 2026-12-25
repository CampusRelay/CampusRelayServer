import re


def validate_password(value: str) -> str:
    if len(value) < 6:
        raise ValueError('密码至少需要 6 位')
    if len(value) > 256:
        raise ValueError('密码长度不能超过 256 位')
    if not re.fullmatch(r'[A-Za-z0-9]+', value):
        raise ValueError('密码只能包含英文字母和数字')
    if not re.search(r'[A-Za-z]', value) or not re.search(r'[0-9]', value):
        raise ValueError('密码必须同时包含英文字母和数字')
    return value
