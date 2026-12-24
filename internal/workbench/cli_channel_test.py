import concurrent.futures
import importlib.util
import io
import json
import re
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

sys.dont_write_bytecode = True
source = Path(__file__).with_name("cli_channel.py").resolve()
spec = importlib.util.spec_from_file_location("channel", source)
channel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(channel)


class ChannelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # macOS /var and /private/var identify one directory. Match the
        # production config resolver so catalog order cannot duplicate it.
        self.home = Path(temporary.name).resolve()
        self.env = {**os.environ, "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home / ".claude"), "TMPDIR": str(self.home)}
        environment = patch.dict(os.environ, self.env)
        environment.start()
        self.addCleanup(environment.stop)
        self.root = self.home / ".local/share/cage/cli-channels"
        root_patch = patch.object(channel, "ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.session = str(uuid.uuid4())
        self.project = str(self.home / "project")

    def history(self, session, workspace, messages):
        path = self.home / ".claude/projects/project" / (session + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"cwd": workspace, "uuid": str(uuid.uuid4()), **message} for message in messages]
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        return path

    def test_turn_tokens_deduplicate_message_blocks_and_reset(self):
        def block(key, **usage):
            return {"type": "assistant", "message": {"id": key, "usage": usage, "content": []}}

        path = self.history(self.session, self.project, [
            {"type": "user", "message": {"content": "first"}},
            block("one", input_tokens=10, output_tokens=1, cache_read_input_tokens=80),
            block("one", input_tokens=10, output_tokens=12, cache_creation_input_tokens=5),
            block("one", output_tokens=12),
            block("two", input_tokens=20, output_tokens=6),
            {**block("side", input_tokens=900), "isSidechain": True},
            {"type": "user", "message": {"content": "second"}},
            block("three", input_tokens=-5, output_tokens=True, cache_read_input_tokens="oops"),
        ])
        turns, *_ = channel.transcript(path)
        self.assertEqual(turns[0]["tokens"], 133)
        self.assertNotIn("tokens", turns[1])

    def test_pending_request_counts_unique_main_requests_until_reply(self):
        prompt = {"type": "user", "message": {"content": "check"}}
        request = {"type": "api-request", "querySource": "repl_main_thread", "uuid": None,
                   "sessionId": self.session, "id": "one"}
        reply = {"type": "assistant", "message": {"content": "ok"}}
        path = self.history(self.session, self.project, [
            prompt, request, reply, request,
            prompt, request, reply, {**request, "id": "two"},
            {**request, "id": "three", "querySource": "subagent"},
            {**request, "id": "four", "sessionId": "other"},
            {**reply, "isSidechain": True}, {**reply, "message": {"model": "<synthetic>"}},
            prompt, {**request, "id": "five"},
        ])
        turns, *_ = channel.transcript(path)
        self.assertEqual([turn.get("pending_request") for turn in turns], [None, 2, 1])

    def test_effort_tracks_only_the_current_main_assistant_turn(self):
        prompt = {"type": "user", "message": {"content": "check"}}
        reply = {"type": "assistant", "message": {"content": 'READY {"thinking":"未报告"}'}}
        path = self.history(self.session, self.project, [
            prompt, {**reply, "message": {**reply["message"], "model": "claude-sonnet-5-6"},
                     "perTurnEffort": "xhigh", "effort": "high"},
            {**reply, "message": {"model": "claude-opus-5-6"}, "isSidechain": True, "effort": "low"},
            {**reply, "message": {"model": "<synthetic>"}, "effort": "medium"},
            prompt, {**reply, "effort": "max"},
            {**prompt, "effort": "low"}, {**reply, "perTurnEffort": {}, "effort": "unknown"},
        ])
        turns, *_ = channel.transcript(path)
        self.assertEqual([turn.get("effort") for turn in turns], ["xhigh", "max", None])
        self.assertEqual([turn.get("model") for turn in turns], ["claude-sonnet-5-6", None, None])

    def test_channel_body_preserves_markup(self):
        request = str(uuid.uuid4())
        body = "show </channel> literally\n<channel cage_request=\"other\">example</channel>"
        self.assertEqual(channel.channel_message('<channel source="cage" cage_request="' + request + '">\n' + body + '\n</channel>'), (request, body))
        self.assertEqual(channel.channel_message('<channel source="session" request_id="' + request + '">\n' + body + '\n</channel>'), (request, body))
        self.assertEqual(channel.clip_text("你好abc", 4), "你")

    def test_resident_channel_reloads_an_atomically_replaced_runtime(self):
        helper = self.home / "cage-claude-account"
        source = helper.with_name("client_runtime.py")
        source.write_text("generation = 1\n")
        with patch.object(channel, "_runtime_cache", None), patch.object(channel.shutil, "which", return_value=str(helper)):
            first = channel.client_runtime()
            self.assertIs(channel.client_runtime(), first)
            self.assertEqual(first["generation"], 1)
            replacement = source.with_suffix(".next")
            replacement.write_text("generation = 2\n")
            replacement.replace(source)
            self.assertEqual(channel.client_runtime()["generation"], 2)

    def test_slash_command_titles_hide_transcript_markup(self):
        command = "<command-message>model</command-message>\n<command-name>/model</command-name>\n<command-args>opus</command-args>"
        path = self.history(self.session, self.project, [
            {"type": "user", "message": {"role": "user", "content": command}},
            {"type": "user", "message": {"role": "user", "content": "<local-command-stdout>Set model to opus</local-command-stdout>"}},
            {"type": "user", "message": {"role": "user", "content": "继续上次的任务"}},
        ])
        self.assertEqual(channel.history_summary(path), (self.project, "/model"))

    def test_account_switch_preserves_tools_and_receipt(self):
        tool = {"type":"tool_use","id":"tool-completed","name":"Bash","input":{"command":"already completed"}}
        path = self.history(self.session,self.project,[
            {"type":"user","message":{"content":"perform task"}},
            {"type":"assistant","message":{"content":[tool]}},
            {"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"tool-completed","content":"done"}]}},
        ])
        connection,switch_id,target = [str(uuid.uuid4()) for _ in range(3)]
        request = {"cli_id":self.session,"config":str(self.home / ".claude"),"connection":connection,"workspace":self.project,"target_cli_id":target,"switch_id":switch_id}
        channel.save(self.root/connection/"state.json",{"cli_id":self.session,"config":request["config"],"workspace":self.project,"busy":False,"requests":{"accepted":"digest"}})
        completed = type("Result",(),{"returncode":0,"stdout":"[]"})()
        original = path.read_bytes()
        with patch.object(channel,"active_sessions",return_value=[]),patch.object(channel.subprocess,"run",return_value=completed):
            result=channel.prepare_account_switch(request)
            self.assertEqual(Path(result["transcript"]).read_bytes(),original)
            replay=channel.prepare_account_switch(request)
            self.assertEqual({key:replay[key] for key in result},result)
        receipt=channel.read_json(Path(result["transcript"]).with_name("receipt.json"))
        self.assertEqual(receipt["requests"],{"accepted":"digest"})
        self.assertEqual(path.read_bytes(),original)
        payload={"hook_event_name":"PreToolUse","session_id":self.session}
        with patch.object(channel.sys,"stdin",io.StringIO(json.dumps(payload))):
            denied=channel.hook(connection)
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"],"deny")
        self.assertTrue(channel.cancel_account_switch(request)["ok"])
        self.assertFalse(Path(result["transcript"]).exists())
        self.assertTrue(path.exists())

    def test_account_switch_refuses_busy_and_keeps_unfinished_tools(self):
        path=self.history(self.session,self.project,[{"type":"assistant","message":{"content":[{"type":"tool_use","id":"uncertain","name":"Bash","input":{}}]}}])
        connection,switch_id,target=[str(uuid.uuid4()) for _ in range(3)]
        request={"cli_id":self.session,"config":str(self.home/".claude"),"connection":connection,"workspace":self.project,"target_cli_id":target,"switch_id":switch_id}
        state={"cli_id":self.session,"config":request["config"],"workspace":self.project,"busy":True}
        channel.save(self.root/connection/"state.json",state)
        with patch.object(channel, "active_sessions", return_value=[]), patch.object(channel.os,"kill") as kill:
            with self.assertRaises(ValueError): channel.prepare_account_switch(request)
            kill.assert_not_called()
        state["busy"]=False
        channel.save(self.root/connection/"state.json",state)
        completed=type("Result",(),{"returncode":0,"stdout":"[]"})()
        # A call that a limit interrupted has no result. The resumed CLI reports
        # it to the model as unknown (TestClaudeCrossAccountResumeOfUnfinishedTool).
        with patch.object(channel,"active_sessions",return_value=[]),patch.object(channel.subprocess,"run",return_value=completed):
            result=channel.prepare_account_switch(request)
        self.assertEqual(Path(result["transcript"]).read_bytes(),path.read_bytes())

    def test_account_switch_follows_the_session_into_subdirectories(self):
        # A session is identified by the folder it started in. Rows recorded in a
        # subdirectory or worktree of the project must not refuse the handoff.
        sub=self.project+"/packages/app"
        path=self.history(self.session,self.project,[{"type":"user","message":{"content":"start"}}])
        with path.open("a") as stream:
            stream.write(json.dumps({"cwd":sub,"uuid":str(uuid.uuid4()),"type":"assistant","message":{"content":"working below"}})+"\n")
        connection,switch_id,target=[str(uuid.uuid4()) for _ in range(3)]
        request={"cli_id":self.session,"config":str(self.home/".claude"),"connection":connection,"workspace":sub,"root":self.project,"target_cli_id":target,"switch_id":switch_id}
        channel.save(self.root/connection/"state.json",{"cli_id":self.session,"config":request["config"],"workspace":sub})
        completed=type("Result",(),{"returncode":0,"stdout":"[]"})()
        with patch.object(channel,"active_sessions",return_value=[]),patch.object(channel.subprocess,"run",return_value=completed):
            result=channel.prepare_account_switch(request)
        self.assertEqual(result["workspace"],self.project)
        self.assertEqual(Path(result["transcript"]).read_bytes(),path.read_bytes())
        # A history that started in another project still does not continue here.
        other=str(uuid.uuid4())
        self.history(other,str(self.home/"elsewhere"),[{"type":"user","message":{"content":"start"}}])
        connection=str(uuid.uuid4())
        request={**request,"cli_id":other,"connection":connection,"switch_id":str(uuid.uuid4()),"workspace":self.project}
        channel.save(self.root/connection/"state.json",{"cli_id":other,"config":request["config"],"workspace":self.project})
        with patch.object(channel,"active_sessions",return_value=[]),patch.object(channel.subprocess,"run",return_value=completed):
            with self.assertRaisesRegex(ValueError,"switch:project"): channel.prepare_account_switch(request)

    def test_account_switch_refusals_leave_the_source_running_and_unfenced(self):
        # Every check that can refuse runs before the source is fenced or
        # stopped; a failure after the fence lifts it again.
        self.history(self.session,str(self.home/"elsewhere"),[{"type":"user","message":{"content":"start"}}])
        connection,switch_id,target=[str(uuid.uuid4()) for _ in range(3)]
        request={"cli_id":self.session,"config":str(self.home/".claude"),"connection":connection,"workspace":self.project,"target_cli_id":target,"switch_id":switch_id}
        channel.save(self.root/connection/"state.json",{"cli_id":self.session,"config":request["config"],"workspace":self.project,"pid":os.getpid()})
        completed=type("Result",(),{"returncode":0,"stdout":"[]"})()
        with patch.object(channel,"active_sessions",return_value=[]),patch.object(channel.subprocess,"run",return_value=completed),patch.object(channel,"terminate_cli") as stop:
            with self.assertRaisesRegex(ValueError,"switch:project"): channel.prepare_account_switch(request)
            stop.assert_not_called()
        self.assertNotIn("account_switch",channel.read_json(self.root/connection/"state.json"))
        self.history(self.session,self.project,[{"type":"user","message":{"content":"start"}}])
        channel.save(self.root/connection/"state.json",{"cli_id":self.session,"config":request["config"],"workspace":self.project})
        with patch.object(channel,"active_sessions",return_value=[]),patch.object(channel.subprocess,"run",return_value=completed),patch.object(channel.os,"replace",side_effect=OSError("disk full")):
            with self.assertRaises(OSError): channel.prepare_account_switch(request)
        state=channel.read_json(self.root/connection/"state.json")
        self.assertNotIn("account_switch",state)
        self.assertFalse(state.get("closed"))
        self.assertFalse((self.root.parent/"cli-account-switches"/switch_id/"receipt.json").exists())

    def test_account_switch_replaces_a_stale_unprepared_fence(self):
        self.history(self.session,self.project,[{"type":"user","message":{"content":"start"}}])
        connection,stale,target=[str(uuid.uuid4()) for _ in range(3)]
        request={"cli_id":self.session,"config":str(self.home/".claude"),"connection":connection,"workspace":self.project,"target_cli_id":target,"switch_id":str(uuid.uuid4())}
        # An earlier helper fenced the session and then refused: no receipt.
        channel.save(self.root/connection/"state.json",{"cli_id":self.session,"config":request["config"],"workspace":self.project,"account_switch":stale})
        completed=type("Result",(),{"returncode":0,"stdout":"[]"})()
        with patch.object(channel,"active_sessions",return_value=[]),patch.object(channel.subprocess,"run",return_value=completed):
            result=channel.prepare_account_switch(request)
            self.assertTrue(Path(result["transcript"]).is_file())
            self.assertEqual(channel.read_json(self.root/connection/"state.json")["account_switch"],request["switch_id"])
            # A fence whose history is already frozen is still respected.
            other={**request,"switch_id":str(uuid.uuid4())}
            with self.assertRaisesRegex(ValueError,"switch:pending"): channel.prepare_account_switch(other)

    def test_descendants_follow_process_parentage(self):
        tree=subprocess.Popen(["/bin/sh","-c","sleep 30 & (sleep 30 & wait) & wait"])
        unrelated=subprocess.Popen(["/bin/sleep","30"])
        self.addCleanup(lambda:[p.kill() or p.wait() for p in (tree,unrelated)])
        deadline=time.monotonic()+5
        while len(channel.descendants(tree.pid))<3 and time.monotonic()<deadline:time.sleep(.05)
        found=channel.descendants(tree.pid)
        self.assertEqual(len(found),3,found)
        self.assertNotIn(str(unrelated.pid),[pid for pid,_ in found])
        self.assertTrue(all(mark==channel.process_fingerprint(pid) for pid,mark in found))
        self.assertEqual(channel.descendants(None),[])

    def switch_with_a_background_command(self,force):
        self.history(self.session,self.project,[{"type":"user","message":{"content":"start"}}])
        source=subprocess.Popen(["/bin/sh","-c","sleep 30 & wait"])
        sibling=subprocess.Popen(["/bin/sleep","30"])
        deadline=time.monotonic()+5
        while not channel.descendants(source.pid) and time.monotonic()<deadline:time.sleep(.05)
        child=int(channel.descendants(source.pid)[0][0])
        self.addCleanup(lambda:[p.kill() or p.wait() for p in (source,sibling)] and None)
        self.addCleanup(lambda:channel.live(child) and os.kill(child,9))
        connection,switch_id,target=[str(uuid.uuid4()) for _ in range(3)]
        request={"cli_id":self.session,"config":str(self.home/".claude"),"connection":connection,"workspace":self.project,"target_cli_id":target,"switch_id":switch_id,"force":force}
        channel.save(self.root/connection/"state.json",{"cli_id":self.session,"config":request["config"],"workspace":self.project,"pid":source.pid})
        rows=[{"pid":source.pid,"sessionId":self.session,"cwd":self.project,"status":"idle","kind":"interactive"}]
        def reap(pid,force=False):
            os.kill(int(pid),9 if force else 15)
            if int(pid)==source.pid:source.wait()
        with patch.object(channel,"active_sessions",return_value=rows),patch.object(channel,"terminate_cli",side_effect=reap):
            result=channel.prepare_account_switch(request)
        self.assertTrue(Path(result["transcript"]).is_file())
        self.assertIsNone(sibling.poll(),"an unrelated session of the account was stopped")
        return child

    def test_account_switch_stops_only_the_source_and_its_children(self):
        # A second, unrelated session of the same account never blocks and is
        # not stopped; the source's own background command stops with it when
        # the stop was confirmed or forced.
        child=self.switch_with_a_background_command(True)
        deadline=time.monotonic()+5
        while channel.live(child) and time.monotonic()<deadline:time.sleep(.05)
        self.assertFalse(channel.live(child),"the source's background command kept running")

    def test_unconfirmed_switch_leaves_background_commands_alone(self):
        # Nobody confirmed stopping the source's work: its children are not
        # killed (the host asks first whenever it knows of running tasks).
        child=self.switch_with_a_background_command(False)
        time.sleep(.3)
        self.assertTrue(channel.live(child),"an unconfirmed switch killed a background command")

    def test_account_switch_names_a_cli_running_outside_the_project(self):
        # A force cannot move a CLI that runs in another folder: the refusal
        # names that folder, and nothing is stopped or fenced.
        self.history(self.session,self.project,[{"type":"user","message":{"content":"start"}}])
        connection,switch_id,target=[str(uuid.uuid4()) for _ in range(3)]
        request={"cli_id":self.session,"config":str(self.home/".claude"),"connection":connection,"workspace":self.project,"target_cli_id":target,"switch_id":switch_id,"force":True}
        channel.save(self.root/connection/"state.json",{"cli_id":self.session,"config":request["config"],"workspace":self.project,"pid":4242})
        outside=str(self.home/"elsewhere")
        rows=[{"pid":4242,"sessionId":self.session,"cwd":outside,"status":"busy","kind":"interactive"}]
        with patch.object(channel,"active_sessions",return_value=rows),patch.object(channel,"terminate_cli") as stop:
            with self.assertRaisesRegex(ValueError,"^switch:outside:"+re.escape(outside)+"$"): channel.prepare_account_switch(request)
            stop.assert_not_called()
        self.assertNotIn("account_switch",channel.read_json(self.root/connection/"state.json"))

    def test_forced_switch_stops_a_working_source_and_returns_unsent_messages(self):
        # At a confirmed limit, or after the person confirmed, a working source
        # is stopped: approvals are dropped (they do not transfer) and a message
        # it never took comes back once; one already in the history does not.
        taken,unsent=str(uuid.uuid4()),str(uuid.uuid4())
        self.history(self.session,self.project,[
            {"type":"user","message":{"content":"first"}},
            {"type":"user","isMeta":True,"message":{"content":'<channel source="session" request_id="'+taken+'">\ntaken before the stop\n</channel>'}},
            {"type":"assistant","message":{"content":[{"type":"tool_use","id":"cut","name":"Bash","input":{"command":"sleep 300","description":"Long build"}}]}},
        ])
        connection,switch_id,target=[str(uuid.uuid4()) for _ in range(3)]
        request={"cli_id":self.session,"config":str(self.home/".claude"),"connection":connection,"workspace":self.project,"target_cli_id":target,"switch_id":switch_id}
        state={"cli_id":self.session,"config":request["config"],"workspace":self.project,"busy":True,"pending_send":unsent,
               "approvals":[{"id":"approval","relay_id":"relay","tool":"Bash","input":{}}],
               "sent":[{"id":taken,"text":"taken before the stop"},{"id":unsent,"text":"waiting behind the limit"}],"requests":{taken:"d1",unsent:"d2"}}
        channel.save(self.root/connection/"state.json",state)
        rows=[{"pid":4242,"sessionId":self.session,"cwd":self.project,"status":"waiting","kind":"interactive"}]
        with patch.object(channel,"active_sessions",return_value=rows),patch.object(channel,"terminate_cli") as stop:
            with self.assertRaisesRegex(ValueError,"switch:(busy|running)"): channel.prepare_account_switch(request)
            stop.assert_not_called()
            self.assertNotIn("account_switch",channel.read_json(self.root/connection/"state.json"))
            result=channel.prepare_account_switch({**request,"force":True})
        self.assertEqual(result["carry"],[{"id":unsent,"text":"waiting behind the limit"}])
        receipt=channel.read_json(Path(result["transcript"]).with_name("receipt.json"))
        self.assertNotIn("approvals",json.dumps(receipt))
        self.assertEqual(receipt["carry"],result["carry"])
        latest=channel.read_json(self.root/connection/"state.json")
        self.assertTrue(latest["closed"])
        self.assertEqual(latest["account_switch"],switch_id)
        self.assertEqual(channel.prepare_account_switch({**request,"force":True})["carry"],result["carry"])

    def test_account_resume_launch_keeps_the_interrupted_note(self):
        switch_id,connection=str(uuid.uuid4()),str(uuid.uuid4())
        frozen=self.root.parent/"cli-account-switches"/switch_id/"history.jsonl"
        frozen.parent.mkdir(parents=True)
        frozen.write_text("{}\n")
        channel.save(frozen.with_name("receipt.json"),{"binding":{},"requests":{"old":"digest"},"carry":[{"id":"x","text":"y"}]})
        note="\n\nInterrupted by the account change: Long build"
        with patch.object(channel,"migrate_cage_policy"), patch.object(channel.os,"execvpe"):
            channel.launch({"id":connection,"session_id":self.session,"prefix":["claude"],"resume_transcript":str(frozen),"switch_id":switch_id,"continue_after_switch":True,"note":note})
        state=channel.read_json(self.root/connection/"state.json")
        self.assertEqual(state["note"],note)
        self.assertTrue(state["resume_task"] and state["account_resume"])
        self.assertEqual(state["approvals"],[])
        self.assertEqual(state["requests"],{"old":"digest"})

    def test_failure_hook_reports_kind_and_new_turn_clears_it(self):
        payload={"hook_event_name":"StopFailure","session_id":self.session,"error":"rate_limit","error_details":"private upstream diagnostic"}
        with patch.object(channel.sys,"stdin",io.StringIO(json.dumps(payload))):channel.hook(self.session)
        state=channel.read_json(self.root/self.session/"state.json")
        self.assertEqual(state["account_failure"],"rate_limit")
        self.assertNotIn("private upstream",json.dumps(state))
        with patch.object(channel.sys,"stdin",io.StringIO(json.dumps({**payload,"hook_event_name":"UserPromptSubmit"}))):channel.hook(self.session)
        self.assertNotIn("account_failure",channel.read_json(self.root/self.session/"state.json"))

    def test_first_display_delta_after_launch(self):
        with channel.state_file(self.session) as state:
            state["display"] = None
        payload = {"hook_event_name":"MessageDisplay","session_id":self.session,"message_id":"reply","index":0,"delta":"hello"}
        with patch.object(channel.sys,"stdin",io.StringIO(json.dumps(payload))):
            channel.hook(self.session)
        self.assertEqual(channel.read_json(self.root / self.session / "state.json")["display"]["text"],"hello")

    def test_ready_channel_wins_over_a_newer_unready_duplicate(self):
        config = str(channel.config_directory("default"))
        ready, starting = str(uuid.uuid4()), str(uuid.uuid4())
        channel.save(self.root / ready / "state.json", {"cli_id":self.session,"config":config,"pid":os.getpid(),"channel_pid":os.getpid(),"updated_at":1})
        channel.save(self.root / starting / "state.json", {"cli_id":self.session,"config":config,"pid":os.getpid(),"channel_pid":None,"updated_at":2})
        self.assertEqual(channel.connection_for(self.session,Path(config))[0],ready)

    def test_launch_retains_pending_permission_mode(self):
        config = str(channel.config_directory("default"))
        channel.save(channel.handoff_receipt(config,self.session),{"resume_task":True,"permission_mode":"manual"})
        connection = str(uuid.uuid4())
        with patch.object(channel,"migrate_cage_policy"), patch.object(channel,"active_sessions",return_value=[]), patch.object(channel.os,"execvpe") as execute:
            channel.launch({"id":connection,"resume":self.session,"prefix":["claude"],"config":config})
        self.assertEqual(execute.call_args.args[1][-2:],["--permission-mode","manual"])
        self.assertTrue(channel.read_json(self.root / connection / "state.json")["resume_task"])

    def test_launch_resumes_a_frozen_history_by_a_jsonl_path(self):
        # The official CLI resumes a path only when it ends in .jsonl; any other
        # value opens its session picker as a search (seen with 2.1.330).
        switch_id,connection=str(uuid.uuid4()),str(uuid.uuid4())
        frozen=self.root.parent/"cli-account-switches"/switch_id/"history.jsonl"
        frozen.parent.mkdir(parents=True)
        frozen.write_text("{}\n")
        channel.save(frozen.with_name("receipt.json"),{"binding":{},"requests":{}})
        with patch.object(channel,"migrate_cage_policy"), patch.object(channel.os,"execvpe") as execute:
            channel.launch({"id":connection,"session_id":self.session,"prefix":["claude"],"resume_transcript":str(frozen),"switch_id":switch_id})
        args=execute.call_args.args[1]
        resumed=args[args.index("--resume")+1]
        self.assertTrue(resumed.endswith("/history.jsonl"),resumed)
        self.assertNotIn("cage",resumed.lower())
        self.assertEqual(Path(resumed).resolve(),frozen.resolve())

    def test_launch_selects_the_configured_session_channel(self):
        connection = str(uuid.uuid4())
        with patch.object(channel, "migrate_cage_policy"), patch.object(channel.os, "execvpe") as execute:
            channel.launch({"id": connection, "prefix": ["claude"]})
        args = execute.call_args.args[1]
        config = channel.read_json(Path(args[args.index("--mcp-config") + 1]))
        selected = args[args.index("--dangerously-load-development-channels") + 1]
        self.assertEqual(selected, "server:" + connection)
        self.assertEqual(list(config["mcpServers"]), [connection])
        settings = channel.read_json(Path(args[args.index("--settings") + 1]))
        self.assertNotIn("cage", json.dumps(config).lower())
        self.assertNotIn("cage", json.dumps(settings).lower())
        self.assertFalse(any(key.upper().startswith("CAGE_") for key in execute.call_args.args[2]))

    def test_origin_is_only_in_the_private_manual_launch_settings(self):
        proof = f"{uuid.uuid4()}.{uuid.uuid4()}.{'a' * 64}"
        for mode, supplied, expected in (("manual", proof, proof), ("manual", "", None), ("", proof, None)):
            with self.subTest(mode=mode, expected=bool(expected)):
                connection = str(uuid.uuid4())
                with patch.object(channel, "migrate_cage_policy"), patch.object(channel.os, "execvpe") as execute:
                    request = {"id": connection, "prefix": ["claude"], "permission_mode": mode}
                    if supplied:
                        request["bridge_env"] = {"CAGE_BRIDGE_ORIGIN": supplied}
                    channel.launch(request)
                folder = self.root / connection
                settings = channel.read_json(folder / "settings.json")
                self.assertEqual(settings.get("env", {}).get("CAGE_BRIDGE_ORIGIN"), expected)
                self.assertNotIn(proof, str(execute.call_args.args[1]))
                self.assertNotIn(proof, (folder / "state.json").read_text())

    def test_all_project_launch_modes_load_only_the_controller_approved_mcp_servers(self):
        proof = f"{uuid.uuid4()}.{uuid.uuid4()}.{'a' * 64}"
        mcp = {"command": "/bin/sh", "args": ["-c", "fixture"], "env": {"CAGE_BRIDGE_ORIGIN": proof}}
        approved = {
            "native-bridge": mcp,
            "ragflow": {"type": "http", "url": "http://127.0.0.1/mcp"},
            "aseprite": {"type": "stdio", "command": "ssh", "args": ["100", "run-mcp"]},
            "context7": {"type": "http", "url": "http://127.0.0.1/context7"},
            "memos": {"type": "http", "url": "http://127.0.0.1/memos"},
        }
        for mode, bound in (("manual", True), ("auto", True), ("", False)):
            with self.subTest(mode=mode), patch.object(channel.sys, "platform", "linux"):
                connection = str(uuid.uuid4())
                with patch.object(channel, "migrate_cage_policy"), patch.object(channel.os, "execvpe") as execute:
                    channel.launch({"id": connection, "prefix": ["claude"], "permission_mode": mode,
                                    "bridge_mcp": approved, "bridge_read": bound})
                args = execute.call_args.args[1]
                folder = self.root / connection
                servers = channel.read_json(folder / "mcp.json")["mcpServers"]
                self.assertIsNotNone(servers.pop(connection, None))
                self.assertEqual(servers, approved)
                self.assertIn("--strict-mcp-config", args)
                self.assertNotIn("--disable-slash-commands", args)
                self.assertEqual(channel.read_json(folder / "state.json")["bridge_read"], bound)
                self.assertNotIn(proof, str(args))

    def test_bridge_auto_approves_only_reads_in_the_bound_manual_session(self):
        connection = str(uuid.uuid4())
        with channel.state_file(connection) as state:
            state.update(bridge_manual=True, bridge_cli_id=self.session, bridge_read=True)
        payload = {"session_id": self.session, "hook_event_name": "PreToolUse", "permission_mode": "default"}

        def check(tool, **overrides):
            event = {**payload, "tool_name": tool, **overrides}
            with patch.object(channel.sys, "stdin", io.StringIO(json.dumps(event))):
                return channel.hook(connection).get("hookSpecificOutput", {}).get("permissionDecision")

        read = "mcp__native-bridge__bridge_read"
        for tool in (read, "mcp__native-bridge__bridge_status", "mcp__native-bridge__bridge_list"):
            self.assertEqual(check(tool), "allow")
        for tool in ("mcp__native-bridge__bridge_send", "mcp__native-bridge__bridge_create",
                     "mcp__other__bridge_read",
                     "mcp__native-bridge__bridge_read_extra", "Write", "Edit", "Bash"):
            self.assertIsNone(check(tool), tool)
        self.assertTrue(channel.read_json(self.root / connection / "state.json")["busy"])
        for mode in ("plan", "acceptEdits", "bypassPermissions"):
            self.assertEqual(check(read, permission_mode=mode), "allow")
        self.assertEqual(check(read, permission_mode="dontAsk"), "deny")
        self.assertEqual(check("mcp__native-bridge__bridge_interrupt"), "ask")
        self.assertEqual(check(read, session_id=str(uuid.uuid4())), "deny")
        with channel.state_file(connection) as state:
            state["account_switch"] = True
        self.assertEqual(check(read), "deny")
        with channel.state_file(connection) as state:
            state.update(account_switch=False, bridge_read=False)
        self.assertIsNone(check(read))

    @unittest.skipUnless(sys.platform == "linux", "Linux Auto bridge policy")
    def test_discussion_can_switch_to_auto_without_changing_manual_startup(self):
        for registered, allowed in ((True, True), (True, False), (False, True)):
            with self.subTest(registered=registered, allowed=allowed):
                connection = str(uuid.uuid4())
                with patch.object(channel.os, "execvpe") as execute:
                    channel.launch({"id": connection, "session_id": self.session, "prefix": ["claude"],
                                    "permission_mode": "manual", "bridge_read": registered, "bridge_allow_auto": allowed})
                args = execute.call_args.args[1]
                self.assertEqual(args[args.index("--permission-mode") + 1], "manual")
                permissions = channel.read_json(self.root / connection / "settings.json")["permissions"]
                self.assertEqual("disableAutoMode" not in permissions, registered and allowed)

                def hook(mode, event="UserPromptSubmit"):
                    payload = {"session_id": self.session, "hook_event_name": event, "permission_mode": mode,
                               "tool_name": "mcp__native-bridge__bridge_interrupt"}
                    with patch.object(channel.sys, "stdin", io.StringIO(json.dumps(payload))):
                        return channel.hook(connection)

                self.assertEqual(hook("default", "SessionStart"), {})
                if registered and allowed:
                    self.assertEqual(hook("auto"), {})
                    self.assertEqual(hook("auto", "PreToolUse")["hookSpecificOutput"]["permissionDecision"], "ask")
                else:
                    self.assertEqual(hook("auto")["decision"], "block")
                self.assertEqual(hook("default"), {})

    @unittest.skipUnless(sys.platform == "linux", "Linux Auto bridge policy")
    def test_opted_in_auto_session_leaves_channel_triggered_tools_to_claude(self):
        connection = str(uuid.uuid4())
        request = {"id": connection, "session_id": self.session, "prefix": ["claude"], "permission_mode": "auto"}
        with self.assertRaises(ValueError):
            channel.launch(request)
        with patch.object(channel.os, "execvpe") as execute:
            channel.launch({**request, "bridge_read": True})
        args = execute.call_args.args[1]
        self.assertEqual(args[args.index("--permission-mode") + 1], "auto")
        self.assertIn("--strict-mcp-config", args)
        self.assertIn("--allow-dangerously-skip-permissions", args)
        settings = channel.read_json(self.root / connection / "settings.json")
        self.assertNotIn("disableBypassPermissionsMode", settings["permissions"])
        self.assertIs(settings["disableAllHooks"], False)
        self.assertEqual(settings["permissions"]["ask"], ["mcp__native-bridge__bridge_interrupt"])
        self.assertNotIn("disableAutoMode", settings["permissions"])

        def run(event, tool=None, mode="auto"):
            payload = {"session_id": self.session, "hook_event_name": event, "permission_mode": mode, "tool_name": tool}
            with patch.object(channel.sys, "stdin", io.StringIO(json.dumps(payload))):
                return channel.hook(connection).get("hookSpecificOutput", {}).get("permissionDecision")

        run("SessionStart")
        self.assertIsNone(run("PreToolUse", "Edit"))
        with channel.state_file(connection) as state:
            state.update(bridge_external=True, pending_send="channel")
        run("UserPromptSubmit")
        for tool in ("Edit", "Bash", "Agent", "Task", "mcp__native-bridge__bridge_send",
                     "mcp__native-bridge__bridge_create"):
            with self.subTest(tool=tool):
                self.assertIsNone(run("PreToolUse", tool))
        self.assertEqual(run("PreToolUse", "mcp__native-bridge__bridge_interrupt"), "ask")
        self.assertEqual(run("PreToolUse", "mcp__native-bridge__bridge_read"), "allow")
        with channel.state_file(connection) as state:
            state.pop("bridge_external_auto")
        self.assertEqual(run("PreToolUse", "mcp__native-bridge__bridge_send"), "ask")
        with channel.state_file(connection) as state:
            state["bridge_external_auto"] = True
        self.assertIsNone(run("PreToolUse", "Bash", mode="bypassPermissions"))
        run("Stop")
        self.assertIsNone(run("PreToolUse", "Edit"))

    @unittest.skipUnless(sys.platform == "linux", "Linux Claude session switches")
    def test_bridge_follows_local_session_switches_in_the_same_claude_process(self):
        runtime = channel.client_runtime()
        bridge = runtime["bridge_follow_session"].__globals__
        connection = str(uuid.uuid4())
        pid, launcher_start = 17, 100
        request = {"id": connection, "session_id": self.session, "prefix": ["claude"], "bridge_read": True}

        def hook(event, session, mode, **extra):
            payload = {"hook_event_name": event, "session_id": session, "cwd": self.project,
                       "permission_mode": mode, **extra}
            with patch.object(channel.sys, "stdin", io.StringIO(json.dumps(payload))):
                return channel.hook(connection)

        for launch_mode, mode in (("auto", "auto"), ("manual", "default")):
            with self.subTest(launch_mode=launch_mode), patch.object(channel.os, "execvpe"), patch.dict(bridge, {
                    "proc_identity": lambda process: {pid: (1, launcher_start), 40: (pid, 110), 41: (40, 111)}.get(process),
                    "pin_bridge_executable": lambda state: None,
                    "claude_manual_policy": lambda: True, "bridge_process_ready": lambda _: True}):
                connection = str(uuid.uuid4())
                other = str(uuid.uuid4())
                channel.launch({**request, "id": connection, "permission_mode": launch_mode})
                with channel.state_file(connection) as state:
                    state.update(pid=pid, bridge_start=launcher_start, channel_pid=19, workspace=self.project)
                with patch.object(channel.os, "getppid", return_value=41), patch.object(channel, "live", return_value=True):
                    self.assertEqual(hook("SessionStart", self.session, mode, source="startup"), {})
                    self.assertTrue(channel.bridge_ready(channel.read_json(self.root / connection / "state.json")))
                    self.assertEqual(hook("SessionEnd", self.session, None, reason="clear"), {})
                    self.assertEqual(hook("SessionStart", other, None, source="clear"), {})
                    with patch.object(channel, "running_sessions", return_value=[]):
                        observed = [item for item in channel.discover({"workspaces": [self.project], "accounts": ["default"]})
                                    if item["cli_id"] == other]
                    self.assertEqual(len(observed), 1)
                    self.assertEqual(observed[0]["cli_id"], other)
                    self.assertEqual(observed[0]["bridge_launch_id"], self.session)
                    self.assertTrue(observed[0]["bridge_cleared"])
                    self.assertFalse(observed[0]["has_history"])
                    self.assertEqual(hook("UserPromptSubmit", other, mode, prompt="切换后继续"), {})
                    self.assertEqual(hook("PreToolUse", other, mode, tool_name="mcp__native-bridge__bridge_read")
                                     ["hookSpecificOutput"]["permissionDecision"], "allow")
                    hook("SessionEnd", self.session, None, reason="clear")  # stale callback
                    state = channel.read_json(self.root / connection / "state.json")
                    self.assertEqual(state["bridge_launch_cli_id"], self.session)
                    self.assertEqual(state["bridge_cli_id"], other)
                    self.assertEqual(state["cli_id"], other)
                    self.assertTrue(channel.bridge_ready(state))
                    self.assertEqual(hook("SessionStart", self.session, mode, source="resume"), {})
                    self.assertEqual(hook("UserPromptSubmit", self.session, mode, prompt="/not-a-test-command"), {})
                    self.assertTrue(channel.bridge_ready(channel.read_json(self.root / connection / "state.json")))
                    self.assertEqual(hook("UserPromptSubmit", self.session, "bypassPermissions"), {})
                    self.assertEqual(hook("UserPromptSubmit", self.session, "dontAsk")["decision"], "block")

    @unittest.skipUnless(sys.platform == "linux", "Linux Claude session switches")
    def test_bridge_rejects_a_session_switch_without_the_original_process_and_workspace(self):
        connection = str(uuid.uuid4())
        new_id = str(uuid.uuid4())
        runtime = channel.client_runtime()
        bridge = runtime["bridge_follow_session"].__globals__
        with channel.state_file(connection) as state:
            state.update(bridge_manual=True, bridge_auto=True, bridge_started=True, cli_id=self.session,
                         bridge_cli_id=self.session, pid=17, bridge_start=100, workspace=self.project)
        payload = {"hook_event_name": "SessionStart", "session_id": new_id, "cwd": self.project,
                   "source": "clear", "permission_mode": "auto"}
        for attrs, caller, start in (({}, 22, 100), ({}, 40, 99),
                                     ({"source": "startup"}, 40, 100), ({"cwd": self.home}, 40, 100)):
            with self.subTest(attrs=attrs, caller=caller, start=start), patch.dict(bridge, {
                    "proc_identity": lambda process: {17: (1, start), 40: (17, 102)}.get(process)}), \
                    patch.object(channel.os, "getppid", return_value=caller):
                event = {**payload, **attrs}
                if isinstance(event["cwd"], Path):
                    event["cwd"] = str(event["cwd"])
                with patch.object(channel.sys, "stdin", io.StringIO(json.dumps(event))):
                    self.assertEqual(channel.hook(connection), {"continue": True})
                with patch.object(channel.sys, "stdin", io.StringIO(json.dumps({**event, "hook_event_name": "UserPromptSubmit"}))):
                    self.assertEqual(channel.hook(connection)["decision"], "block")
                state = channel.read_json(self.root / connection / "state.json")
                self.assertNotIn("bridge_launch_cli_id", state)
                self.assertEqual(state["cli_id"], self.session)
                self.assertTrue(state["bridge_started"])

    @unittest.skipIf(os.name == "nt", "POSIX guest launcher")
    def test_model_and_effort_reach_direct_and_bound_claude_only(self):
        channel.client_runtime()
        helper = "/usr/local/bin/cage-claude-account"
        bound = ["env", "CAGE_CLAUDE_SUBJECT=" + "a" * 64, helper, "run", "default"]
        for prefix in (["claude"], bound, ["ccs", "work"]):
            for model, effort in (("claude-sonnet-5-6", "medium"), ("sonnet", ""), ("", "xhigh"), ("", "")):
                with self.subTest(prefix=prefix, model=model, effort=effort), \
                        patch.object(channel, "migrate_cage_policy"), patch.object(channel.os, "execvpe") as execute, \
                        patch.object(channel.runpy, "run_path", return_value={"profile": str, "has_status_line": lambda _: True}):
                    channel.launch({"id": str(uuid.uuid4()), "prefix": prefix,
                                    "discussion_model": model, "discussion_effort": effort})
                    args = execute.call_args.args[1]
                    self.assertEqual(args[:len(prefix)], prefix)
                    for flag, value in (("--model", model), ("--effort", effort)):
                        self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == flag],
                                         [value] if value and prefix[0] != "ccs" else [])

    @unittest.skipIf(os.name == "nt", "POSIX guest launcher")
    def test_bound_default_launch_uses_the_claude_login_shell_config(self):
        channel.client_runtime()
        helper = "/usr/local/bin/cage-claude-account"
        prefix = ["env", "CAGE_CLAUDE_SUBJECT=" + "a" * 64, helper, "run", "default"]
        for inherited in (None, str(self.home / "explicit-config")):
            with self.subTest(inherited=inherited), patch.dict(os.environ), patch.dict(channel._controller_context), \
                    patch.object(channel, "migrate_cage_policy"), patch.object(channel.os, "execvpe") as execute, \
                    patch.object(channel.runpy, "run_path", return_value={"profile": str, "has_status_line": lambda _: True}):
                if inherited is None:
                    os.environ.pop("CLAUDE_CONFIG_DIR", None)
                else:
                    os.environ["CLAUDE_CONFIG_DIR"] = inherited
                channel.launch({"id": str(uuid.uuid4()), "prefix": prefix, "config": str(self.home / ".claude")})
                self.assertEqual(execute.call_args.args[1][:5], prefix)
                self.assertEqual(execute.call_args.args[2].get("CLAUDE_CONFIG_DIR"), inherited)

    @unittest.skipIf(os.name == "nt", "POSIX guest launcher")
    def test_default_shared_launch_ignores_guest_auto_shims(self):
        cage = self.home / ".local/share/cage"
        default_bin = self.home / "default-bin"
        shims = [cage / "auto-shims", cage / "orca/shims", cage / "t3code/shims"]
        with patch.dict(os.environ, {"PATH": os.pathsep.join(str(path) for path in [*shims, default_bin])}), \
                patch.object(channel, "migrate_cage_policy"), patch.object(channel.os, "execvpe") as execute:
            channel.launch({"id": str(uuid.uuid4()), "prefix": ["claude"]})
        self.assertEqual(execute.call_args.args[2]["PATH"], str(default_bin))

    @unittest.skipIf(os.name == "nt", "POSIX guest launcher")
    def test_bridge_launch_keeps_manual_mode_on_create_and_resume(self):
        runtime = channel.client_runtime()
        ready = runtime["bridge_runtime_ready"].__globals__
        for resume in (False, True):
            with self.subTest(resume=resume), patch.object(channel, "migrate_cage_policy"), \
                    patch.object(channel, "active_sessions", return_value=[]), patch.object(channel.os, "execvpe") as execute:
                connection = str(uuid.uuid4())
                request = {"id": connection, "session_id": self.session, "prefix": ["claude"], "permission_mode": "manual"}
                if resume:
                    request["resume"] = self.session
                channel.launch(request)
                args = execute.call_args.args[1]
                self.assertEqual(args[args.index("--permission-mode") + 1], "manual")
                self.assertEqual("--disable-slash-commands" in args, sys.platform != "linux")
                state = channel.read_json(self.root / connection / "state.json")
                self.assertFalse(channel.bridge_ready(state))
                payload = {"session_id": self.session, "cwd": self.project,
                           "hook_event_name": "SessionStart"}
                with patch.object(channel.sys, "stdin", io.StringIO(json.dumps(payload))):
                    channel.hook(connection)
                if sys.platform != "linux":
                    continue
                self.assertIn("--strict-mcp-config", args)
                self.assertNotIn("--setting-sources", args)
                self.assertIn("--allow-dangerously-skip-permissions", args)
                with channel.state_file(connection) as state, patch.dict(ready, {
                        "claude_manual_policy": lambda: True, "bridge_process_ready": lambda _: True}):
                    self.assertFalse(channel.bridge_ready(state))
                    state["channel_pid"] = os.getpid()
                with patch.dict(ready, {"claude_manual_policy": lambda: False, "bridge_process_ready": lambda _: True}):
                    self.assertFalse(channel.bridge_ready(channel.read_json(self.root / connection / "state.json")),
                                     "legacy managed policy must still refuse sends")
                with patch.dict(ready, {"claude_manual_policy": lambda: True, "bridge_process_ready": lambda _: True}):
                    state = channel.read_json(self.root / connection / "state.json")
                    self.assertEqual(state["permission_mode"], "")
                    self.assertTrue(channel.bridge_ready(state))
                    payload.update(hook_event_name="PreToolUse", permission_mode="dontAsk")
                    with patch.object(channel.sys, "stdin", io.StringIO(json.dumps(payload))):
                        refused = channel.hook(connection)
                    self.assertEqual(refused["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertFalse(channel.bridge_ready(channel.read_json(self.root / connection / "state.json")))

    @unittest.skipUnless(sys.platform == "linux", "Linux process attestation")
    def test_bridge_session_start_pins_the_running_image_before_upgrade(self):
        runtime = channel.client_runtime()
        binary = self.home / "claude"
        shutil.copy(sys.executable, binary)
        with subprocess.Popen([str(binary), "-I", "-S", "-c", "import time; print('ready', flush=True); time.sleep(30)"],
                              stdout=subprocess.PIPE) as child:
            try:
                self.assertEqual(child.stdout.readline(), b"ready\n")
                process = Path("/proc") / str(child.pid)
                state = {"pid": child.pid, "bridge_start": runtime["proc_identity"](child.pid)[1],
                         "channel_pid": os.getpid(), "bridge_manual": True, "cli_id": self.session,
                         "bridge_cli_id": self.session}
                payload = {"session_id": self.session, "permission_mode": "default"}
                runtime["bridge_permission_decision"](state, payload, "SessionStart")
                pinned = state["bridge_executable"]
                replacement = self.home / "replacement"
                shutil.copy("/bin/true", replacement)
                replacement.replace(binary)
                self.assertEqual((process / "exe").stat().st_nlink, 0)
                identity = runtime["bridge_executable_identity"]
                self.assertEqual(identity(json.loads(json.dumps(state)), process, str(binary)), pinned)
                legacy = {**state, "bridge_executable": None}
                runtime["pin_bridge_executable"](legacy)
                self.assertIsNone(legacy["bridge_executable"])
                self.assertIsNone(identity(legacy, process, str(binary)))
                with patch.dict(runtime["bridge_runtime_issue"].__globals__, {"claude_manual_policy": lambda: True}):
                    self.assertEqual(channel.bridge_status(legacy), {"bridge_ready": False, "bridge_issue": "program_changed"})
                self.assertIsNone(runtime["bridge_launch_record"]("next")["bridge_executable"])
            finally:
                child.terminate()

    @unittest.skipUnless(sys.platform == "linux", "Linux process attestation")
    def test_bridge_process_proof_checks_launch_and_handshake_generation(self):
        runtime = channel.client_runtime()
        proc = self.home / "proc"
        pid, channel_pid = 17, 18
        for process, parent, started in ((pid, 1, 100), (channel_pid, pid, 102)):
            directory = proc / str(process)
            directory.mkdir(parents=True)
            (directory / "stat").write_text(f"{process} (claude) S {parent} " + "0 " * 17 + str(started))
        binary = self.home / "claude"
        binary.touch()
        (proc / str(pid) / "exe").symlink_to(binary)
        config = channel.config_directory("default")
        connection = str(uuid.uuid4())
        folder = self.root / connection
        settings = {"hooks": {event: [{"hooks": [{}]}] for event in ("UserPromptSubmit", "PreToolUse")}}
        runtime["bridge_launch_settings"](settings)
        channel.save(folder / "settings.json", settings)
        channel.save(folder / "mcp.json", {"mcpServers": {}})
        channel.save(config / "sessions" / f"{pid}.json", {"pid": pid, "sessionId": self.session, "version": "2.1.337"})
        state = {"pid": pid, "channel_pid": channel_pid, "bridge_start": 100, "bridge_channel_start": 102,
                 "bridge_connection": connection, "bridge_cli_id": self.session, "config": str(config)}
        facts = [str(binary), "--settings", str(folder / "settings.json"), "--mcp-config", str(folder / "mcp.json"),
                 "--dangerously-load-development-channels", "server:" + connection,
                 "--permission-mode", "manual", "--strict-mcp-config", "--setting-sources", ""]
        cmdline = proc / str(pid) / "cmdline"
        for launcher in ("--session-id", "--resume"):
            args = [*facts, launcher, self.session]
            cmdline.write_bytes(os.fsencode("\0".join(args) + "\0"))
            self.assertTrue(runtime["bridge_process_ready"](state, proc))
            new_id = str(uuid.uuid4())
            rotated = {**state, "bridge_launch_cli_id": self.session, "bridge_cli_id": new_id}
            self.assertFalse(runtime["bridge_process_ready"](rotated, proc))
            running = config / "sessions" / f"{pid}.json"
            channel.save(running, {"pid": pid, "sessionId": new_id, "version": "2.1.337"})
            self.assertTrue(runtime["bridge_process_ready"](rotated, proc))
            self.assertFalse(runtime["bridge_process_ready"](state, proc))
            channel.save(running, {"pid": pid, "sessionId": self.session, "version": "2.1.337"})
            self.assertFalse(runtime["bridge_process_ready"]({**state, "bridge_start": 99}, proc))
            self.assertFalse(runtime["bridge_process_ready"]({**state, "bridge_channel_start": 101}, proc))
            self.assertFalse(runtime["bridge_process_ready"]({**state, "bridge_cli_id": str(uuid.uuid4())}, proc))
            unscoped = [arg for arg in args if arg != "--strict-mcp-config"]
            cmdline.write_bytes(os.fsencode("\0".join(unscoped) + "\0"))
            self.assertFalse(runtime["bridge_process_ready"](state, proc))
            cmdline.write_bytes(os.fsencode("\0".join([*unscoped, "--disable-slash-commands"]) + "\0"))
            self.assertTrue(runtime["bridge_process_ready"](state, proc))
            for unsupported in ("--dangerously-skip-permissions", "--permission-mode=bypassPermissions", "--setting-sources=user"):
                cmdline.write_bytes(os.fsencode("\0".join([*args, unsupported]) + "\0"))
                self.assertFalse(runtime["bridge_process_ready"](state, proc), unsupported)

        old_auto_state = {**state, "bridge_auto": True}
        auto_state = {**old_auto_state, "bridge_external_auto": True}
        auto_args = [*("auto" if arg == "manual" else arg for arg in facts if arg != "--strict-mcp-config"),
                     "--resume", self.session]
        runtime["bridge_launch_settings"](settings, True)
        channel.save(folder / "settings.json", settings)
        switchable = {**state, "bridge_manual": True, "bridge_read": True, "bridge_allow_auto": True}
        for launcher in ("--session-id", "--resume"):
            cmdline.write_bytes(os.fsencode("\0".join([*facts, launcher, self.session]) + "\0"))
            self.assertTrue(runtime["bridge_process_ready"](switchable, proc))
            self.assertFalse(runtime["bridge_process_ready"](state, proc))
            self.assertFalse(runtime["bridge_process_ready"]({**switchable, "bridge_read": False}, proc))
        cmdline.write_bytes(os.fsencode("\0".join(auto_args) + "\0"))
        self.assertFalse(runtime["bridge_process_ready"](auto_state, proc))
        cmdline.write_bytes(os.fsencode("\0".join([*auto_args, "--strict-mcp-config"]) + "\0"))
        self.assertTrue(runtime["bridge_process_ready"](auto_state, proc))
        self.assertTrue(runtime["bridge_process_ready"](old_auto_state, proc))
        check = runtime["bridge_runtime_ready"]
        fresh = {**auto_state, "bridge_manual": True, "cli_id": self.session, "bridge_started": True,
                 "permission_mode": ""}
        with patch.dict(check.__globals__, {
                "claude_manual_policy": lambda: True,
                "bridge_process_ready": lambda candidate: runtime["bridge_process_ready"](candidate, proc)}):
            live = lambda process: process in (pid, channel_pid)
            self.assertTrue(check(fresh, live), "Auto can receive the first message before a hook reports the mode")
            issue = runtime["bridge_runtime_issue"]
            self.assertEqual(issue({**fresh, "permission_mode": "unverified"}, live), "permission")
            self.assertEqual(issue({**fresh, "channel_pid": None}, live), "channel_offline")
            self.assertEqual(issue({**fresh, "bridge_started": False}, live), "session_pending")
            self.assertEqual(issue({**fresh, "closed": True}, live), "terminal_closed")
            self.assertFalse(check({**fresh, "permission_mode": "unverified"}, live))
            self.assertFalse(check({**fresh, "bridge_started": False}, live))
            self.assertFalse(check({**fresh, "channel_pid": None}, live))
            self.assertFalse(check({**fresh, "bridge_channel_start": 101}, live))
            self.assertFalse(check({**fresh, "bridge_launch_cli_id": self.session}, live))
            cmdline.write_bytes(os.fsencode("\0".join([*auto_args, "--strict-mcp-config", "--permission-mode=manual"]) + "\0"))
            self.assertFalse(check(fresh, live))
            cmdline.write_bytes(os.fsencode("\0".join([*auto_args, "--strict-mcp-config"]) + "\0"))
            installed = self.home / "installed"
            installed.hardlink_to(binary)
            original = cmdline.read_bytes()
            cmdline.write_bytes(os.fsencode(installed) + original[len(os.fsencode(binary)):])
            pinned = fresh.copy()
            runtime["pin_bridge_executable"](pinned, proc)
            replacement = self.home / "new-image"
            replacement.touch()
            replacement.replace(installed)
            self.assertTrue(check(pinned, live))
            self.assertFalse(check(fresh, live))
            self.assertFalse(check({**pinned, "bridge_channel_start": 101}, live))
            self.assertFalse(check({**pinned, "bridge_start": 99}, live))
            changed = {**pinned, "bridge_executable": [*pinned["bridge_executable"][:-1], -1]}
            runtime["pin_bridge_executable"](changed, proc)
            self.assertEqual(issue(changed, live), "identity")
            cmdline.write_bytes(original)
            self.assertFalse(check(pinned, live))
        settings["permissions"].pop("ask")
        channel.save(folder / "settings.json", settings)
        self.assertFalse(runtime["bridge_process_ready"](auto_state, proc))
        settings["permissions"] = {"disableBypassPermissionsMode": "disable",
            "ask": ["mcp__native-bridge__bridge_create", "mcp__native-bridge__bridge_send",
                    "mcp__native-bridge__bridge_interrupt"]}
        channel.save(folder / "settings.json", settings)
        self.assertTrue(runtime["bridge_process_ready"](old_auto_state, proc))
        self.assertFalse(runtime["bridge_process_ready"](auto_state, proc))

    @unittest.skipUnless(sys.platform == "linux", "Linux Cage policy")
    def test_claude_policy_update_and_explicit_personal_launch(self):
        runtime = channel.client_runtime()
        policy = self.home / "managed-settings.json"
        old = {"permissions": {"defaultMode": "bypassPermissions"}, "tui": "fullscreen", "channelsEnabled": True}
        channel.save(policy, old)
        runtime["install_claude_policy"](policy)
        self.assertEqual(channel.read_json(policy), runtime["CLAUDE_MANUAL_POLICY"])
        self.assertEqual(channel.read_json(policy.with_name(policy.name + ".cage-before-manual")), old)
        channel.save(policy, {**old, "channelsEnabled": False})
        runtime["install_claude_policy"](policy)
        self.assertFalse(channel.read_json(policy)["channelsEnabled"])
        launch = runtime["personal_claude_arguments"]
        old_bridge = runtime["terminal_claude_arguments"](["claude"], ["claude"], True, "")
        self.assertEqual(old_bridge[old_bridge.index("--permission-mode") + 1], "manual")
        self.assertIn("--disable-slash-commands", old_bridge)
        new_bridge = runtime["channel_terminal_arguments"](["claude"], ["claude"], True, "")
        self.assertNotIn("--disable-slash-commands", new_bridge)
        self.assertIn("--strict-mcp-config", new_bridge)
        with patch.dict(launch.__globals__, {"claude_manual_policy": lambda: True}):
            for args in ([], ["--continue"], ["--resume", self.session]):
                self.assertEqual(launch(args), ["--permission-mode", "bypassPermissions", *args])
            for args in (["--permission-mode=manual"], ["--print"], ["auth", "status"]):
                self.assertEqual(launch(args), args)

    def test_terminal_denial_clears_stale_approval_only_after_its_cli_is_idle(self):
        config = channel.config_directory("default")
        transcript = self.history(self.session, self.project, [
            {"type": "user", "message": {"content": "run the probe"}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "one", "name": "Bash"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "one", "is_error": True}]}}
        ])
        p = config / "sessions" / f"{os.getpid()}.json"
        now = time.time()
        with channel.state_file(self.session) as state:
            state.update(pid=os.getpid(), channel_pid=os.getpid(), cli_id=self.session, config=str(config),
                         busy=True, approvals=[{"id": "pending", "tool": "Bash", "received_at": now}])
        row = {"pid": os.getpid(), "sessionId": self.session, "status": "waiting", "waitingFor": "tool permission"}
        channel.save(p, row)
        os.utime(p, (now + 1, now + 1))
        self.assertTrue(channel.view(config, self.session, transcript)["active"])
        self.assertIn("approval", channel.view(config, self.session, transcript)["turns"][-1])
        channel.save(p, {**row, "status": "idle", "waitingFor": None})
        os.utime(p, (now - 1, now - 1))
        self.assertTrue(channel.view(config, self.session, transcript)["active"])
        channel.save(p, {**row, "status": "idle", "waitingFor": None, "sessionId": str(uuid.uuid4())})
        os.utime(p, (now + 1, now + 1))
        self.assertTrue(channel.view(config, self.session, transcript)["active"])
        channel.save(p, {**row, "status": "idle", "waitingFor": None})
        os.utime(p, (now + 1, now + 1))
        with patch.object(channel, "running_sessions", return_value=[]):
            listed = channel.discover({"accounts": ["default"], "workspaces": [self.project]})
        self.assertEqual(len(listed), 1)
        self.assertFalse(listed[0]["active"])
        view = channel.view(config, self.session, transcript)
        self.assertFalse(view["active"])
        self.assertEqual(view["turns"][-1]["tools"][0]["status"], "failed")
        self.assertNotIn("approval", view["turns"][-1])
        stored = channel.read_json(self.root / self.session / "state.json")
        self.assertFalse(stored["busy"])
        self.assertEqual(stored["approvals"], [])

    def test_launch_adds_bound_directories_as_literal_arguments(self):
        directory = self.home / "backend ' $literal"
        directory.mkdir()
        connection = str(uuid.uuid4())
        with patch.object(channel, "migrate_cage_policy"), patch.object(channel.os, "execvpe") as execute:
            channel.launch({"id": connection, "prefix": ["claude"], "additional_directories": [str(directory)]})
        args = execute.call_args.args[1]
        self.assertEqual(args[args.index("--add-dir") + 1], str(directory))
        self.assertFalse(any(key.upper().startswith("CAGE_") for key in execute.call_args.args[2]))
        with patch.object(channel, "migrate_cage_policy"), patch.object(channel.os, "execvpe") as execute:
            with self.assertRaisesRegex(ValueError, "项目文件夹未连接"):
                channel.launch({"id": str(uuid.uuid4()), "prefix": ["claude"], "additional_directories": [str(directory / "missing")]})
            execute.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX executable fixture")
    def test_bound_directory_reaches_isolated_child_and_host_write(self):
        default = Path(self.project)
        default.mkdir()
        extra = self.home / "backend ' $literal"
        extra.mkdir()
        binaries = self.home / "bin"
        binaries.mkdir()
        executable = binaries / "claude"
        executable.write_text("#!" + sys.executable + "\n" +
            "import json,os,sys\nfrom pathlib import Path\n" +
            "directory=Path(sys.argv[sys.argv.index('--add-dir')+1])\n" +
            "(directory/'from-child.txt').write_text('shared')\n" +
            "print(json.dumps({'cwd':os.getcwd(),'args':sys.argv[1:],'env':dict(os.environ)}))\n")
        executable.chmod(0o700)
        env = {**self.env, "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", os.defpath), "CAGE_TEST_INTERNAL": "must-stay-internal"}
        request = {"id": str(uuid.uuid4()), "prefix": ["claude"], "additional_directories": [str(extra)]}
        result = subprocess.run([sys.executable, "-I", str(source), "launch", json.dumps(request)],
            cwd=default, env=env, capture_output=True, text=True, timeout=10, check=True)
        received = json.loads(result.stdout)
        self.assertEqual(received["cwd"], str(default))
        self.assertEqual(received["args"][received["args"].index("--add-dir")+1], str(extra))
        self.assertFalse(any(key.upper().startswith("CAGE_") for key in received["env"]))
        self.assertEqual((extra / "from-child.txt").read_text(), "shared")

    def test_handoff_preserves_executing_tools(self):
        request = {"cli_id":self.session, "config":str(self.home / ".claude"), "workspace":self.project}
        for status in ("busy", None):
            rows = [{"sessionId":self.session, "pid":1234, "cwd":self.project, "status":status, "kind":"interactive"}]
            with patch.object(channel, "active_sessions", return_value=rows), patch.object(channel.os, "kill") as kill:
                self.assertTrue(channel.handoff_session(request)["running"])
                kill.assert_not_called()

    def test_handoff_rechecks_idle_identity_and_waits_for_exit(self):
        request = {"cli_id":self.session, "config":str(self.home / ".claude"), "workspace":self.project}
        row = {"sessionId":self.session, "pid":1234, "cwd":self.project, "status":"idle", "kind":"interactive"}
        with patch.object(channel, "active_sessions", return_value=[row]), patch.object(channel, "live", return_value=False), patch.object(channel.os, "kill") as kill:
            self.assertFalse(channel.handoff_session(request)["running"])
            kill.assert_called_once_with(1234, channel.signal.SIGTERM)
        with patch.object(channel, "active_sessions", side_effect=[[row], [{**row, "status":"busy"}]]), patch.object(channel.os, "kill") as kill:
            self.assertTrue(channel.handoff_session(request)["running"])
            kill.assert_not_called()

    def test_handoff_waiting_task_requires_fresh_approval(self):
        request = {"cli_id":self.session, "config":str(self.home / ".claude"), "workspace":self.project}
        row = {"sessionId":self.session, "pid":1234, "cwd":self.project, "status":"waiting", "kind":"interactive"}
        with patch.object(channel, "active_sessions", return_value=[row]), patch.object(channel, "live", return_value=False), patch.object(channel.os, "kill") as kill:
            self.assertFalse(channel.handoff_session(request)["running"])
            kill.assert_called_once_with(1234, channel.signal.SIGTERM)
        self.assertTrue(channel.read_json(channel.handoff_receipt(request["config"], self.session))["resume_task"])
        with patch.object(channel, "active_sessions", return_value=[{**row, "cwd":self.project + "-other"}]), patch.object(channel.os, "kill") as kill:
            with self.assertRaises(ValueError): channel.handoff_session(request)
            kill.assert_not_called()

    @patch.object(channel, "running_sessions", return_value=[])
    def test_catalog_activity_requires_live_busy_process(self, _registry):
        self.history(self.session, self.project, [{"type":"user", "message":{"content":"hello"}}])
        connection = str(uuid.uuid4())
        with channel.state_file(connection) as state:
            state.update(cli_id=self.session, config=str(self.home / ".claude"), workspace=self.project,
                         pid=os.getpid(), busy=True)
        request = {"accounts":["default"], "workspaces":{self.project:self.project}}
        item = channel.discover(request)[0]
        self.assertTrue(item["active"])
        self.assertTrue(item["running"])
        self.assertTrue(channel.view(self.home / ".claude", self.session)["active"])
        with channel.state_file(connection) as state:
            state["busy"] = False
        item = channel.discover(request)[0]
        self.assertFalse(item["active"], "idle CLI was shown as active")
        self.assertTrue(item["running"], "idle owned process was shown as stopped")
        with channel.state_file(connection) as state:
            state.update(busy=True, closed=True)
        item = channel.discover(request)[0]
        self.assertFalse(item["active"], "closed CLI retained activity")
        self.assertFalse(item["running"])

    def test_discovery_reports_external_idle_process_and_clears_after_exit(self):
        self.history(self.session, self.project, [{"type":"user", "message":{"content":"hello"}}])
        other = str(uuid.uuid4())
        self.history(other, self.project, [{"type":"user", "message":{"content":"other"}}])
        request = {"accounts":["default"], "workspaces":{self.project:self.project}}
        registry = [{"sessionId": self.session, "pid": os.getpid(), "status":"idle"}]
        completed = subprocess.CompletedProcess([], 0, json.dumps(registry), "")
        with patch.object(channel.subprocess, "run", return_value=completed) as run:
            found = {item["cli_id"]: item for item in channel.discover(request)}
            self.assertTrue(found[self.session]["running"])
            self.assertFalse(found[self.session]["active"])
            self.assertFalse(found[other]["running"])
            self.assertEqual(run.call_count, 1, "registry must be read once per config, not per history")
            self.assertEqual(run.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"], str(self.home / ".claude"))
            completed.stdout = "[]"
            self.assertFalse(any(item["running"] for item in channel.discover(request)))

    def test_discovery_identifies_desktop_from_live_registration_only(self):
        self.history(self.session, self.project, [{"type":"user", "entrypoint":"claude-desktop", "message":{"content":"hello"}}])
        request = {"accounts":["default"], "workspaces":{self.project:self.project}}
        row = {"sessionId":self.session, "pid":os.getpid(), "startedAt":123, "status":"idle"}
        registry = self.home / ".claude/sessions" / (str(os.getpid()) + ".json")
        channel.save(registry, {**row, "entrypoint":"claude-desktop"})
        with patch.object(channel, "running_sessions", return_value=[row]):
            for entrypoint in ("claude-desktop", "claude-desktop-3p", "local-agent", "local_agent", "remote_desktop", "cli", "claude-vscode", "sdk-ts", "", "future-client"):
                with self.subTest(entrypoint=entrypoint):
                    channel.save(registry, {**row, "entrypoint":entrypoint})
                    self.assertEqual(channel.discover(request)[0]["claude_desktop"], entrypoint in ("claude-desktop", "claude-desktop-3p", "local-agent", "local_agent", "remote_desktop"))
            for invalid in ({**row, "startedAt":122}, {**row, "sessionId":str(uuid.uuid4())}, {**row, "pid":1}):
                channel.save(registry, {**invalid, "entrypoint":"claude-desktop"})
                self.assertFalse(channel.discover(request)[0]["claude_desktop"], "stale registration claimed Desktop ownership")
            registry.write_text("invalid json")
            self.assertFalse(channel.discover(request)[0]["claude_desktop"])
            registry.unlink()
            self.assertFalse(channel.discover(request)[0]["claude_desktop"], "transcript origin was used as live ownership")
            row["entrypoint"] = "claude-desktop"
            self.assertTrue(channel.discover(request)[0]["claude_desktop"], "explicit CLI source was ignored")
        with patch.object(channel, "running_sessions", return_value=[]):
            self.assertFalse(channel.discover(request)[0]["claude_desktop"])

    def test_purge_removes_only_target_transcripts_and_retries(self):
        target = self.history(self.session, self.project, [{"type":"user", "message":{"content":"delete this"}}])
        other = self.history(str(uuid.uuid4()), self.project, [{"type":"user", "message":{"content":"keep this"}}])
        child = target.parent / self.session / "subagents" / "agent-fixture.jsonl"
        child.parent.mkdir(parents=True)
        child.write_text("child history")
        project_file = self.home / "project" / "main.py"
        project_file.parent.mkdir()
        project_file.write_text("project content")
        request = {"cli_id":self.session, "account":"default", "workspace":self.project, "expect_history":True}
        with patch.object(channel, "active_sessions", return_value=[{"pid": 1}]):
            with self.assertRaises(ValueError): channel.purge_session(request)
        self.assertTrue(target.exists())
        with patch.object(channel, "active_sessions", return_value=[]):
            with self.assertRaises(ValueError): channel.purge_session({**request, "workspace":self.project + "-other"})
            self.assertTrue(channel.purge_session(request)["ok"])
            self.assertTrue(channel.purge_session(request)["ok"])
        self.assertFalse(target.exists())
        self.assertFalse(child.parent.parent.exists())
        self.assertTrue(other.exists())
        self.assertEqual(project_file.read_text(), "project content")

    def test_only_cage_default_policy_is_migrated(self):
        policy = self.home / "managed-settings.json"
        original = {"permissions": {"defaultMode": "bypassPermissions"}, "tui": "fullscreen"}
        policy.write_text(json.dumps(original))
        def path(value):
            return policy if str(value) == "/etc/claude-code/managed-settings.json" else Path(value)
        def migrate(args, **kwargs):
            code = args[-1].replace("/etc/claude-code/managed-settings.json", str(policy))
            exec(code, {"__name__": "migration_test"})
        with patch.object(channel, "Path", path), patch.object(channel.sys, "platform", "linux"), patch.object(channel.subprocess, "run", side_effect=migrate) as run:
            self.assertTrue(channel.migrate_cage_policy())
            self.assertTrue(json.loads(policy.read_text())["channelsEnabled"])
            backup = policy.with_name("managed-settings.json.cage-before-channels")
            self.assertEqual(json.loads(backup.read_text()), original)
            blocked = {**original, "channelsEnabled": False}
            policy.write_text(json.dumps(blocked))
            channel.migrate_cage_policy()
            self.assertEqual(json.loads(policy.read_text()), blocked)
            self.assertEqual(run.call_count, 1)

    @patch.object(channel, "running_sessions", return_value=[])
    def test_history_projects_and_channel_identity(self, _registry):
        request = str(uuid.uuid4())
        self.history(self.session, self.project + "/nested", [
            {"type": "user", "message": {"content": "desktop question"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "desktop answer"}]}},
            {"type": "assistant", "message": {"model":"<synthetic>", "content": [{"type": "text", "text": "No response requested."}]}},
            {"type": "user", "isMeta": True, "message": {"content": "system metadata"}},
            {"type": "user", "isMeta": True, "message": {"content": '<channel source="cage" cage_request="' + request + '">\nphone question\n</channel>'}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "private tool output"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "phone answer"}]}},
        ])
        self.history(str(uuid.uuid4()), self.project + "-other", [{"type": "user", "message": {"content": "outside project"}}])
        found = channel.discover({"accounts": ["default"], "workspaces": [self.project]})
        self.assertEqual([item["cli_id"] for item in found], [self.session])
        view = channel.view(channel.config_directory("default"), self.session)
        self.assertFalse(view["can_send"])
        self.assertEqual(len(view["turns"]), 2)
        self.assertEqual(view["turns"][1]["id"], request)
        self.assertEqual(view["turns"][1]["prompt"], "phone question")
        self.assertEqual(view["turns"][1]["text"], "phone answer")
        self.assertNotIn("private tool output", json.dumps(view))

    def test_history_pairs_tool_only_rows_and_keeps_task_notice(self):
        self.history(self.session, self.project, [
            {"type": "user", "message": {"content": "run"}},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "tool-1", "name": "Bash", "input": {"description": "检查结果", "command": "private-command"}},
                {"type": "tool_use", "id": "tool-2", "name": "Read", "input": {"file_path": "result.md"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tool-2", "content": "private-output"},
                {"type": "tool_result", "tool_use_id": "tool-1", "is_error": True},
            ]}},
            {"type": "user", "isMeta": True, "message": {"content": "<task-notification><summary>完成</summary></task-notification>"}},
        ])
        view = channel.view(channel.config_directory("default"), self.session)
        self.assertEqual(len(view["turns"]), 2)
        tools = view["turns"][0]["tools"]
        self.assertEqual([(t["name"], t["status"], t["detail"]) for t in tools],
                         [("Bash", "failed", "检查结果"), ("Read", "completed", "result.md")])
        self.assertTrue(view["turns"][1]["prompt"].startswith("<task-notification>"))
        self.assertNotIn("private-", json.dumps(view))

    def test_concurrent_send_and_stale_approval(self):
        with channel.state_file(self.session) as state:
            state.update(cli_id=self.session, config=str(channel.config_directory("default")), workspace=self.project,
                         pid=os.getpid(), bridge_manual=True, bridge_cli_id=self.session, permission_mode="")
        guest = """import runpy, sys
module = runpy.run_path(sys.argv[1])
runtime = module['client_runtime']()['bridge_runtime_ready'].__globals__
runtime.update(claude_manual_policy=lambda: True, bridge_process_ready=lambda _: True)
module['serve'](sys.argv[2])
"""
        process = subprocess.Popen([sys.executable, "-I", "-c", guest, str(source), self.session],
                                   env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def stop():
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()
            process.stderr.close()
        self.addCleanup(stop)
        def event(message):
            process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            process.stdin.flush()
        event({"id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
        handshake = json.loads(process.stdout.readline())["result"]
        self.assertIn("claude/channel/permission", handshake["capabilities"]["experimental"])
        self.assertNotIn("cage", json.dumps(handshake).lower())
        self.assertNotIn("guest", json.dumps(handshake).lower())
        event({"method": "notifications/initialized"})
        path = self.root / self.session / "state.json"

        def rpc(**fields):
            result = subprocess.run([sys.executable, "-I", str(source), "rpc", "-"], env=self.env, text=True,
                                    input=json.dumps({"cli_id": self.session, "connection": self.session, **fields}), capture_output=True, check=True)
            return json.loads(result.stdout)

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and channel.read_json(path).get("channel_pid") != process.pid:
            time.sleep(0.01)
        self.assertEqual(channel.read_json(path).get("channel_pid"), process.pid)
        request = str(uuid.uuid4())
        self.assertIn("error", rpc(action="send", request_id=request, text="once", bridge=True))
        start = {"session_id": self.session, "cwd": self.project, "hook_event_name": "SessionStart"}
        with patch.object(channel.sys, "stdin", io.StringIO(json.dumps(start))):
            channel.hook(self.session)
        if sys.platform != "linux":
            confirmed = {**start, "permission_mode": "default"}
            with patch.object(channel.sys, "stdin", io.StringIO(json.dumps(confirmed))):
                channel.hook(self.session)
        external = " \t\ufeff/mcp"
        with concurrent.futures.ThreadPoolExecutor(2) as workers:
            replies = list(workers.map(lambda _: rpc(action="send", request_id=request, text=external, bridge=True), range(2)))
        self.assertEqual(replies, [{"ok": True}, {"ok": True}])
        sent = json.loads(process.stdout.readline())
        self.assertEqual(sent["method"], "notifications/claude/channel")
        self.assertEqual(sent["params"]["content"], "外部消息正文：\n" + external)
        self.assertEqual(sent["params"]["meta"]["request_id"], request)
        self.assertEqual(channel.read_json(path)["sent"][-1]["text"], external)
        self.assertEqual(channel.client_runtime()["external_channel_text"]("请说明 /mcp"), "请说明 /mcp")
        self.assertFalse(select.select([process.stdout], [], [], 0.1)[0])
        self.assertIn("error", rpc(action="send", request_id=request, text="changed"))
        event({"method": "notifications/claude/channel/permission_request", "params": {
            "request_id": "abcde", "tool_name": "Bash", "input_preview": '{"command":"echo test"}'}})
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not channel.read_json(path).get("approvals"):
            time.sleep(0.01)
        approval = channel.read_json(path)["approvals"][0]
        self.assertIn("error", rpc(action="approve", approval_id=str(uuid.uuid4()), allow=True))
        self.assertEqual(rpc(action="approve", approval_id=approval["id"], allow=False), {"ok": True})
        self.assertEqual(json.loads(process.stdout.readline())["params"], {"request_id": "abcde", "behavior": "deny"})
        self.assertIn("error", rpc(action="approve", approval_id=approval["id"], allow=True))
        with channel.state_file(self.session) as state:
            state["resume_task"] = True
        self.assertEqual(rpc(action="resume"), {"ok":True})
        self.assertEqual(rpc(action="resume"), {"ok":True})
        resumed = json.loads(process.stdout.readline())
        self.assertEqual(resumed["params"]["meta"], {"resume":"true"})
        self.assertFalse(select.select([process.stdout], [], [], 0.1)[0], "resume was injected twice")


if __name__ == "__main__":
    unittest.main()
