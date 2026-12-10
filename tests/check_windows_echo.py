"""Compare a fixed read-only command under the inherited and MXC-preferred policies."""
import argparse
import json
from pathlib import Path

from openai_codex.client import CodexClient, CodexConfig
from openai_codex.generated.v2_all import CommandExecResponse, WindowsSandboxReadinessResponse


def check(cli, cwd, prefer_mxc):
    overrides = ("features.prefer_mxc=true",) if prefer_mxc else ()
    config = CodexConfig(codex_bin=str(cli), cwd=str(cwd), config_overrides=overrides)
    report = {"selection": "prefer_mxc" if prefer_mxc else "inherited"}
    with CodexClient(config) as client:
        client.initialize()
        readiness = client.request("windowsSandbox/readiness", None, response_model=WindowsSandboxReadinessResponse)
        report["readiness"] = readiness.status.value
        try:
            reply = client.request("command/exec", {
                "command": ["cmd.exe", "/d", "/c", "echo worker-ready"], "cwd": str(cwd),
                "sandboxPolicy": {"type": "readOnly", "networkAccess": False}, "timeoutMs": 10000,
            }, response_model=CommandExecResponse)
            report.update(exit_code=reply.exit_code, stdout=reply.stdout.strip(), stderr=reply.stderr.strip())
        except Exception as exc:
            report["error"] = str(exc)
    print(json.dumps(report), flush=True)
    return report.get("exit_code") == 0 and report.get("stdout") == "worker-ready"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("cwd", type=Path)
    args = parser.parse_args()
    check(args.cli.resolve(strict=True), args.cwd.resolve(strict=True), False)
    raise SystemExit(0 if check(args.cli.resolve(), args.cwd.resolve(), True) else 1)
