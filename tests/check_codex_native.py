"""Pinned native CLI smoke check using a local, synthetic Responses endpoint."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
from unittest.mock import patch

from dardatech_platform import codex_provider, codex_catalog
from docsrc.core.semantic_provider import ProviderError
from docsrc.core import semantic_pipeline, semantic_protocol

requests = []
reply = '{"documents":{"1":{"existing_topics":[1],"summary":"Synthetic funding analysis."}},"new_topics":[]}'


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        if self.path.split("?")[0] != "/v1/responses":
            self.send_error(404)
            return
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        requests.append((self.headers.get("Authorization"), data))
        events = [
            {"type":"response.created","response":{"id":"resp_fixture"}},
            {"type":"response.output_item.done","item":{"type":"message","role":"assistant",
                "id":"msg_fixture","phase":"final_answer","content":[{"type":"output_text","text":reply}]}},
            {"type":"response.completed","response":{"id":"resp_fixture","end_turn":True,
                "usage":{"input_tokens":42,"input_tokens_details":None,
                         "output_tokens":7,"output_tokens_details":None,"total_tokens":49}}},
        ]
        raw = "".join("event: "+e["type"]+"\ndata: "+json.dumps(e)+"\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.send_header("Content-Length",str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main():
    server = ThreadingHTTPServer(("127.0.0.1",0), Fixture)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Capture the real native protocol for failure diagnosis in this synthetic
    # CI fixture only. Production inference continues to discard raw diagnostics.
    ci = os.environ.get("GITHUB_ACTIONS") == "true"
    trace = {}
    real_run = codex_provider.bounded_stdout

    def traced_run(argv, **kwargs):
        try:
            trace["events"] = real_run(argv, **kwargs)
            return trace["events"]
        finally:
            if ci and kwargs["stderr_path"].is_file():
                with kwargs["stderr_path"].open("rb") as stream:
                    trace["stderr"] = stream.read(16384)

    try:
        with tempfile.TemporaryDirectory(prefix="docsrc-native-codex-") as temp:
            home = Path(temp)
            codex_home = home / ".codex"
            codex_home.mkdir()
            # Test the production bundled-catalog path with the actual
            # pinned binary, an empty login/config and no provider secrets.
            with patch.dict(os.environ,{"HOME":str(home),"CODEX_HOME":str(codex_home),
                                        "PATH":os.environ["PATH"]},clear=True):
                catalog=codex_catalog.model_catalog()
            assert catalog["source"]=="bundled", {k:v for k,v in catalog.items() if k!="models"}
            assert catalog["models"], "native model catalog returned no picker entries"
            assert all(m["value"]=="codex:"+m["id"] for m in catalog["models"])
            print("Native Codex model catalog passed:",len(catalog["models"]),"models.")
            (codex_home/"config.toml").write_text(
                'model="gpt-6.2-sol"\nmodel_provider="fixture"\nmodel_reasoning_effort="medium"\n'
                'approval_policy="on-request"\nsandbox_mode="danger-full-access"\n'
                '[features]\nshell_tool=true\nhooks=true\n'
                '[mcp_servers.bad]\ncommand="must-not-start"\n'
                '[model_providers.fixture]\nname="Fixture"\nwire_api="responses"\n'
                f'base_url="http://127.0.0.1:{server.server_port}/v1"\n'
                'env_key="DOCSRC_FIXTURE_KEY"\n', encoding="utf-8")
            env={"HOME":str(home),"CODEX_HOME":str(codex_home),"PATH":os.environ["PATH"],
                 "DOCSRC_FIXTURE_KEY":"synthetic-key","NO_PROXY":"127.0.0.1,localhost"}
            claim={"topics":["finance"],"documents":[{"version_id":"a"*32,"text":"Synthetic funding analysis."}]}
            wire,schema=semantic_protocol.model_request(claim)
            with patch.dict(os.environ,env,clear=True), patch.object(codex_provider,"bounded_stdout",side_effect=traced_run):
                result=semantic_pipeline.infer_classification("codex",semantic_pipeline.SYSTEM,claim,max_output_tokens=1024)
            assert result.response == {"protocol":semantic_protocol.PROTOCOL,"result":json.loads(reply)}, result.response
            assert (result.input_tokens,result.output_tokens)==(42,7)
            assert len(requests)==1, len(requests)
            auth,payload=requests[0]
            assert auth=="Bearer synthetic-key"
            assert payload["model"]=="gpt-6.2-sol"
            assert payload.get("reasoning",{}).get("effort")=="medium"
            output_format=payload.get("text",{}).get("format",{})
            assert output_format.get("type")=="json_schema", output_format
            assert output_format.get("strict") is True, output_format
            assert output_format.get("schema")==schema, output_format
            assert "a"*32 not in json.dumps(payload)
            # Reject exposure of agent execution, network or MCP tools. Some
            # Codex built-ins (e.g. apply_patch) may still be advertised; the
            # deny-root profile prevents those from accessing files.
            for tool in payload.get("tools",[]):
                name=str(tool.get("name") or tool.get("type") or "")
                assert name not in {"exec_command","shell","shell_command","view_image",
                    "web_search","web_search_preview","write_stdin","spawn_agent","code_mode"}, name
                assert not name.startswith("mcp__"), name
            print("Native Codex fixture passed (one synthetic request).")
    except (ProviderError, AssertionError) as exc:
        print("Synthetic Responses request count:", len(requests), flush=True)
        if ci:
            for key in ("events", "stderr"):
                if key in trace:
                    print("Synthetic fixture "+key+":", trace[key][:16384].decode("utf-8",errors="replace"),
                          flush=True)
        if isinstance(exc, ProviderError):
            raise SystemExit("Native Codex fixture failed: "+json.dumps(exc.detail())) from None
        raise
    finally:
        server.shutdown()
        server.server_close()


if __name__=="__main__":
    main()
