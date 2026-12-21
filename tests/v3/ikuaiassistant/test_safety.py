"""安全策略、预览与执行入口的离线回归测试。"""
import importlib.util
import sys
import shlex
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import pytest

ROOT = Path(__file__).resolve().parents[3]
DIR = ROOT / 'plugins.v3' / 'ikuaiassistant'


def load_safety():
    """独立加载纯策略模块，不初始化宿主或联网。"""
    spec = importlib.util.spec_from_file_location('ikuai_safety_test', DIR / 'safety.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


S = load_safety()


@pytest.mark.parametrize('command', [
    'monitor system', 'monitor interfaces',
    'monitor clients-online --page-size 200', 'network dns get',
    'log system list --human-time --page-size 20 --order desc --order-by id',
    'routing stream five-tuple list --page-size 50',
    'routing stream load-balance list --page-size 50',
    'monitor traffic-load --ip 192.0.2.1 --mac aa:bb:cc:dd:ee:ff',
    'monitor client-protocols --ip 192.0.2.1 --mac aa:bb:cc:dd:ee:ff',
    'version',
    'network dhcp list --page 1 --page-size 50',
    'objects ip list --format json',
    'security acl list',
    'users online get --format json',
    'vpn wireguard peers',
    'system backup list',
    'system upgrade check',
    'system upgrade status',
    'log arp list --human-time',
])
def test_read_commands(command):
    """查询类命令判定为只读，走通用的只读放行。"""
    assert S.check_command(shlex.split(command)) == {'ok': True, 'write': False}


@pytest.mark.parametrize('command', [
    'routing stream five-tuple create --name "电信DNS" --dst-addr "218.85.152.99,218.85.157.99" --dst-port "53" --protocol any --interface wan1 --priority 1 --comment "电信DNS分流"',
    'routing stream five-tuple toggle 15 --enabled no --format json',
    'routing stream five-tuple update 15 --dst-port "8080,8443"',
    'routing stream five-tuple delete 15 --yes',
    'network dhcp create --name Office --interface lan1 --addr-pool 192.168.1.100-192.168.1.200',
    'network dns set --dns1 223.5.5.5 --dns2 119.29.29.29',
    'objects ip delete 3',
    'qos ip toggle 5 --enabled no',
    'security acl create --name allow --action accept --protocol tcp --dst-port 80',
    'users kick 12',
    'system upgrade start',
    'system backup restore --yes',
    'vpn wireguard peer-create --name test',
    'wireless blacklist create --name test',
])
def test_write_commands_require_preview(command):
    """创建、更新、删除、启停、踢人等写操作统一归类为写操作，需预览确认。"""
    assert S.check_command(shlex.split(command)) == {'ok': True, 'write': True}


@pytest.mark.parametrize('command', [
    'unknown list',
    'auth status',
    'auth set-token abc',
    'auth clear',
    'repl',
    'completion bash',
    'help',
    'routing',
])
def test_rejected_commands(command):
    """未知顶级命令、插件本地凭据命令与缺少子命令的命令一律拒绝。"""
    assert not S.check_command(shlex.split(command))['ok']


def test_argument_limits():
    """参数数量、长度或控制字符越界时拒绝执行。"""
    assert not S.check_command(['monitor', 'system'] + ['x'] * 201)['ok']
    assert not S.check_command(['monitor', 'system', 'x' * 4097])['ok']
    assert not S.check_command(['monitor', 'system', 'a\x00b'])['ok']


def test_write_preview():
    """写入正确分类且预览只能成功消费一次。"""
    args = shlex.split('routing stream five-tuple toggle 15 --enabled no')
    assert S.check_command(args)['write']
    store = S.PreviewStore()
    key = store.create(args)
    assert store.consume(key, args)[0]
    assert not store.consume(key, args)[0]


def test_five_tuple_create_preview():
    """五元组创建先预览、再按同一参数一次性消费。"""
    args = shlex.split(
        'routing stream five-tuple create --name "电信DNS" --dst-addr 218.85.152.99 '
        '--dst-port 53 --protocol any --interface wan1'
    )
    assert S.check_command(args)['write']
    store = S.PreviewStore()
    key = store.create(args)
    assert store.consume(key, args)[0]
    assert not store.consume(key, args)[0]


def test_expiry_and_mismatch(monkeypatch):
    """模拟时间推进并拒绝篡改目标。"""
    monkeypatch.setattr(S.time, 'monotonic', lambda: 100)
    store = S.PreviewStore()
    key = store.create(['original'])
    assert not store.consume(key, ['changed'])[0]
    key = store.create(['original'])
    monkeypatch.setattr(S.time, 'monotonic', lambda: 401)
    assert not store.consume(key, ['original'])[0]


def test_concurrent_consume_and_isolation():
    """并发消费仅成功一次且不同实例不能共享预览。"""
    store = S.PreviewStore()
    key = store.create(['sample'])
    assert not S.PreviewStore().consume(key, ['sample'])[0]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: store.consume(key, ['sample'])[0], range(20)))
    assert sum(results) == 1


def test_capacity():
    """预览缓存有界。"""
    store = S.PreviewStore()
    for _ in range(300):
        store.create(['sample'])
    assert len(store._items) == 256
