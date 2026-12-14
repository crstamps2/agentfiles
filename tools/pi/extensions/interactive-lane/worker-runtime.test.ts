import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import test from "node:test";

// Two real Pi processes, one local scripted provider. No account, live ticket or Orca installation needed.
test(
	"a mid-stream RPC correction reaches the busy print worker on its next model request",
	{ skip: !process.env.PI_TEST_CLI, timeout: 20000 },
	async (t) => {
		const cwd = mkdtempSync(join(tmpdir(), "ticket-chat-runtime-"));
		t.after(() => rmSync(cwd, { recursive: true, force: true }));
		const bin = join(cwd, ".local/bin");
		mkdirSync(bin, { recursive: true });
		// The test runner only answers interactive status. A lease or control action fails the test.
		writeFileSync(
			join(bin, "agent-loop-python"),
			`#!/bin/sh\n[ "$2:$3" = interactive:status ] || exit 99\nprintf '%s\\n' '{"ticket":"FIXTURE-1","mode":"autonomous"}'\n`,
			{ mode: 0o700 },
		);
		const note = "Use List Meta in this fixture.";
		const workerRequests: string[] = [];
		const busy = Promise.withResolvers<void>(),
			delivered = Promise.withResolvers<void>();
		const chatBusy = Promise.withResolvers<void>(),
			steerAccepted = Promise.withResolvers<void>();
		t.after(() => {
			delivered.resolve();
			steerAccepted.resolve();
		});
		let chatRequests = 0;
		const server = createServer(async (req, res) => {
			const parts = [];
			for await (const chunk of req) parts.push(chunk);
			const body = JSON.parse(Buffer.concat(parts).toString());
			let delta: object = { role: "assistant", content: "fixture response" },
				finish = "stop";
			if (body.tools?.some((tool: { function?: { name: string } }) => tool.function?.name === "ticket_guidance")) {
				if (++chatRequests === 1) {
					chatBusy.resolve();
					await steerAccepted.promise;
				} else if (chatRequests === 2) {
					delta = {
						role: "assistant",
						tool_calls: [{ index: 0, id: "fixture-call", type: "function", function: { name: "ticket_guidance", arguments: "{}" } }],
					};
					finish = "tool_calls";
				}
			} else {
				workerRequests.push(JSON.stringify(body.messages));
				if (workerRequests.length === 1) {
					busy.resolve();
					await delivered.promise;
				}
			}
			res.writeHead(200, { "Content-Type": "text/event-stream" });
			for (const choice of [
				{ delta, finish_reason: null },
				{ delta: {}, finish_reason: finish },
			])
				res.write(
					"data: " +
						JSON.stringify({
							id: "local",
							object: "chat.completion.chunk",
							model: "fixture",
							created: 1,
							choices: [{ index: 0, ...choice }],
						}) +
						"\n\n",
				);
			res.end("data: [DONE]\n\n");
		});
		await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
		t.after(() => {
			server.closeAllConnections();
			server.close();
		});
		const address = server.address();
		assert.ok(address && typeof address !== "string");
		writeFileSync(
			join(cwd, "models.json"),
			JSON.stringify({
				providers: {
					localfixture: {
						baseUrl: `http://127.0.0.1:${address.port}/v1`,
						api: "openai-completions",
						apiKey: "fixture",
						models: [{ id: "fixture" }],
					},
				},
			}),
		);
		const flags = [
			"--model",
			"localfixture/fixture",
			"--no-session",
			"--no-extensions",
			"--no-mcp",
			"--no-skills",
			"--no-context-files",
			"--no-approve",
		];
		const env = { PATH: process.env.PATH, HOME: cwd, PI_CODING_AGENT_DIR: cwd };
		const ext = (file: string) => fileURLToPath(new URL(file, import.meta.url));
		const worker = spawn(
			process.execPath,
			[process.env.PI_TEST_CLI!, "-p", ...flags, "--no-tools", "-e", ext("./writer-receiver.ts"), "Start the local fixture."],
			{ cwd, env: { ...env, AL_GUIDANCE_WORKTREE: cwd, AL_TICKET: "FIXTURE-1" }, stdio: ["ignore", "ignore", "pipe"] },
		);
		t.after(() => worker.kill());
		worker.stderr.resume();
		const exit = new Promise((resolve) => worker.once("exit", resolve));
		await Promise.race([busy.promise, exit.then((rc) => Promise.reject(new Error(`worker exited early: ${rc}`)))]);
		const chat = spawn(
			process.execPath,
			[process.env.PI_TEST_CLI!, "--mode", "rpc", ...flags, "--tools", "ticket_guidance", "-e", ext("./index.ts")],
			{ cwd, env: { ...env, AF_REPO: cwd, ORCA_STRUCTURED_SESSION: "test-chat" }, stdio: ["pipe", "pipe", "pipe"] },
		);
		t.after(() => chat.kill());
		chat.stderr.resume();
		let seen = false;
		const lines = createInterface({ input: chat.stdout });
		chat.stdin.write(JSON.stringify({ type: "prompt", message: "What are you working on?" }) + "\n");
		await chatBusy.promise;
		chat.stdin.write(JSON.stringify({ type: "steer", id: "live-note", message: note }) + "\n");
		for await (const line of lines) {
			const event = JSON.parse(line);
			if (event.type === "response" && event.id === "live-note") {
				assert.equal(event.success, true);
				steerAccepted.resolve();
			}
			assert.notEqual(event.type, "extension_ui_request", "guidance must not prompt for a handoff");
			if (event.type === "tool_execution_end" && event.toolName === "ticket_guidance") {
				assert.ok(!event.isError, JSON.stringify(event.result));
				seen = true;
				delivered.resolve();
			}
			if (event.type === "agent_settled") break;
		}
		assert.ok(seen, "chat did not deliver guidance");
		assert.equal(await exit, 0);
		assert.equal(workerRequests.length, 2);
		assert.ok(!workerRequests[0].includes(note));
		assert.equal(workerRequests[1].split(note).length - 1, 1);
		assert.match(workerRequests[1], /not approval/);
	},
);
