"""腾讯云 tccli：diagnostic 工具的参数白名单、只读判定和凭证注入。"""
import asyncio

import pytest

from kubedoor_tools import executor as executor_module
from kubedoor_tools.executor import _validate_cli, validate_diagnostic
from kubedoor_tools.policy import classify_operation
from kubedoor_tools.executor import ToolError


@pytest.fixture(autouse=True)
def credentials():
    executor_module.TENCENTCLOUD_ENV.clear()
    executor_module.TENCENTCLOUD_ENV.update({
        "TENCENTCLOUD_SECRET_ID": "AKIDtest",
        "TENCENTCLOUD_SECRET_KEY": "test-secret",
        "TENCENTCLOUD_REGION": "ap-guangzhou",
    })
    yield executor_module.TENCENTCLOUD_ENV
    executor_module.TENCENTCLOUD_ENV.clear()


def test_tccli_read_and_write_commands_are_validated():
    program, argv, files = _validate_cli("diagnostic", {
        "program": "tccli",
        "argv": ["cdb", "DescribeDBInstances", "--region", "ap-guangzhou", "--Limit", "20"],
    })
    assert (program, argv, files) == ("tccli", ["cdb", "DescribeDBInstances", "--region", "ap-guangzhou", "--Limit", "20"], {})
    # 嵌套参数、点号、等号写法
    program, argv, _ = _validate_cli("diagnostic", {
        "program": "tccli",
        "argv": ["cdb", "DescribeDBInstances", "--Filters.0.Name", "instance-name", "--Offset=0"],
    })
    assert argv[-1] == "--Offset=0"
    assert validate_diagnostic({"program": "tccli", "argv": ["redis", "DescribeInstances", "--region", "ap-shanghai"]})[0] == "tccli"
    # --Endpoint 是 DTS / DBS 的业务参数（大写 E），不是全局 --endpoint
    program, argv, _ = _validate_cli("diagnostic", {
        "program": "tccli",
        "argv": ["dbs", "CreateConnectTestJob", "--Endpoint", '{"DatabaseType":"mysql","Password":"<pwd>"}'],
    })
    assert argv[2] == "--Endpoint"


def test_tccli_requires_platform_credentials():
    executor_module.TENCENTCLOUD_ENV.clear()
    with pytest.raises(ToolError) as error:
        _validate_cli("diagnostic", {"program": "tccli", "argv": ["cdb", "DescribeDBInstances"]})
    assert error.value.code == "CREDENTIALS_MISSING"


@pytest.mark.parametrize("argv", [
    ["cvm", "DescribeInstances"],                                    # 非数据库服务
    ["sts", "GetCallerIdentity"],                                    # 测试连接用的 STS 不开放给模型
    ["cdb", "describeDBInstances"],                                  # Action 必须大写开头
    ["cdb"],                                                          # 缺 Action
    ["cdb", "DescribeDBInstances", "--secretId", "AKIDx"],            # 覆盖凭证
    ["cdb", "DescribeDBInstances", "--SecretId", "AKIDx"],            # 大小写变体也不行
    ["cdb", "DescribeDBInstances", "--endpoint", "evil.example"],     # 换接入点
    ["cdb", "DescribeDBInstances", "--profile", "other"],             # 读其他配置档
    ["cdb", "DescribeDBInstances", "--cli-input-json", "/etc/passwd"],# 读本地文件
    ["cdb", "DescribeDBInstances", "--region"],                       # 缺值
    ["cdb", "DescribeDBInstances", "ap-guangzhou"],                   # 位置参数只能有服务名和 Action
    ["cdb", "DescribeDBInstances", "--region", "--endpoint"],         # 值不能是另一个选项
])
def test_tccli_rejects_unsafe_arguments(argv):
    with pytest.raises(ToolError):
        _validate_cli("diagnostic", {"program": "tccli", "argv": argv})


def test_tccli_rejects_stdin_and_workspace_files():
    with pytest.raises(ToolError):
        _validate_cli("diagnostic", {"program": "tccli", "argv": ["cdb", "DescribeDBInstances"], "stdin": "x"})
    with pytest.raises(ToolError):
        _validate_cli("diagnostic", {"program": "tccli", "argv": ["cdb", "DescribeDBInstances"], "files": {"a": "b"}})


@pytest.mark.parametrize("action,read_only", [
    ("DescribeDBInstances", True),
    ("InquiryPriceCreateDBInstances", True),
    ("GetDBInstanceInfo", True),
    ("ListInstances", True),
    ("QueryInstanceList", True),
    ("CheckResource", True),
    ("CreateDBInstance", False),
    ("ModifyDBInstanceSpec", False),
    ("DeleteDBInstance", False),
    ("StartDBInstance", False),
    ("SwitchDBInstanceMasterSlave", False),
])
def test_tccli_action_prefix_decides_read_only(action, read_only):
    result = classify_operation("diagnostic", {"program": "tccli", "argv": ["cdb", action]})
    assert result["read_only"] is read_only
    # 腾讯云只读和变更是两行独立权限：只读默认所有级别都能用，变更默认只有管理员
    assert result["ops"] == (["tencentcloud.read"] if read_only else ["tencentcloud.write"])


async def test_tccli_subprocess_gets_only_the_tencent_credentials(monkeypatch, tmp_path):
    captured = {}

    class Input:
        def write(self, data):
            return None

        async def drain(self):
            return None

        def close(self):
            return None

    class Process:
        returncode = 0

        def __init__(self):
            self.stdin = Input()
            self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
            self.stdout.feed_data(b'{"Response": {"RequestId": "r"}}')
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self):
            return 0

    async def spawn(executable, *argv, **options):
        captured["executable"] = executable
        captured["argv"] = argv
        captured["env"] = options["env"]
        captured["cwd"] = options["cwd"]
        return Process()

    monkeypatch.setattr(executor_module.shutil, "which", lambda program: "/usr/local/bin/" + program)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    executor = executor_module.KubernetesExecutor()
    try:
        result = await executor.execute("diagnostic", {
            "program": "tccli", "argv": ["cdb", "DescribeDBInstances", "--region", "ap-guangzhou"],
        })
        assert result["success"] is True
        assert captured["env"]["TENCENTCLOUD_SECRET_ID"] == "AKIDtest"
        assert captured["env"]["TENCENTCLOUD_SECRET_KEY"] == "test-secret"
        assert captured["env"]["TENCENTCLOUD_REGION"] == "ap-guangzhou"
        # HOME 指向临时目录，不读镜像里的 ~/.tccli；其他子进程的环境变量不包含密钥
        assert captured["env"]["HOME"] != ""
        assert "KUBECONFIG" not in captured["env"]
    finally:
        await executor.close()
