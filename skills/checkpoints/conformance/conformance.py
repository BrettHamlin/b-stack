"""Python target module exercised by capture_py.py during conformance checks."""
from __future__ import annotations


class Point:
    def __init__(self, x: int, y: int) -> None:
        self.y = y
        self.x = x


class Node:
    def __init__(self, label: str) -> None:
        self.label = label
        self.next: Node | None = None


class OrderError(ValueError):
    pass


def primitives():
    return {
        'zero': 0,
        'int': -42,
        'float': 3.5,
        'bool_t': True,
        'bool_f': False,
        'null': None,
        'str': 'café "😀"\n\t\\',
        'nan': float('nan'),
        'inf': float('inf'),
        'ninf': float('-inf'),
        'sci_small': 1e-7,
        'sci_huge': 1.5e300,
        'sci_e21': 1e21,
        'f_1e_5': 1e-5,
        'f_0001': 0.0001,
        'f_1_5e_10': 1.5e-10,
        'f_subnorm': 5e-324,
        'f_max': 1.7976931348623157e308,
        'f_neg0': -0.0,
        'bytes': bytes([0x00, 0x0F, 0xDE, 0xAD, 0xBE, 0xEF]),
    }


def ordering():
    return {
        'uni': {'\U0001f600': 1, '\ufffd': 2},
        'str_set': {'\U0001f600', '\ufffd'},
        'int_set': {3, 1, 2},
        'float_set': {1e-5, 0.01, 0.0001, 1.5e-10, 5e-324, 1.7976931348623157e308},
        'obj': Point(1, 2),
    }


def limits():
    node = Node('root')
    node.next = node
    return {
        'dict': {'a': {'b': {'c': 1}}},
        'arr': {'a': {'b': [1]}},
        'set': {'a': {'b': {1}}},
        'cycle': node,
    }


def ignored():
    return {
        'trace': 99,
        'keep': 1,
        'items': [{'tmp': 1, 'v': 2}],
        'nested': {'secret': 'x', 'ok': 2},
    }


def step(n: int) -> int:
    return n


def mid() -> dict[str, str]:
    return {'k': 'v'}


def flag() -> bool:
    return True


def label() -> str:
    return 'hi'


def items_list() -> list[int]:
    return [1, 2, 3]


def empty_list() -> list[int]:
    return []


def empty_dict() -> dict[str, int]:
    return {}


def nil_val():
    return None


def sci_val() -> float:
    return 1e-7


def big_int() -> int:
    return 1 << 60


def parse_lit() -> int:
    return 7


def err(msg: str):
    raise OrderError(msg)


def run(case: str):
    if case == 'all':
        primitives()
        ordering()
        limits()
        ignored()
        step(10)
        mid()
        step(20)
        flag()
        label()
        items_list()
        empty_list()
        empty_dict()
        nil_val()
        sci_val()
        big_int()
        parse_lit()
        return 'ok'
    if case == 'err_msg':
        return err('  bad input  ')
    if case == 'err_empty':
        return err('')
    raise ValueError(f'unknown case: {case}')
