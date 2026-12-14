import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { randomUUID } from "node:crypto";
import { activeWriters, openWriter, sendGuidance } from "./writer-guidance.ts";

test("only the active writer for this ticket receives a suggestion, once", async (t) => {
	const cwd = mkdtempSync("/tmp/pi-guidance-test-");
	t.after(() => rmSync(cwd, { recursive: true, force: true }));
	const seen: string[] = [];
	const stop = await openWriter("CASE-1", cwd, async (text) => {
		seen.push(text);
	});
	try {
		const id = randomUUID();
		for (let i = 0; i < 2; i++) await sendGuidance("CASE-1", cwd, id, "Use List Meta here", activeWriters("CASE-1", cwd), () => true);
		assert.deepEqual(seen, ["Use List Meta here"]);
		await assert.rejects(
			sendGuidance("OTHER-2", cwd, id, "different ticket", activeWriters("OTHER-2", cwd), () => true),
			/No active/,
		);
		const second = await openWriter("CASE-1", cwd, async () => assert.fail("must not broadcast"));
		try {
			await assert.rejects(
				sendGuidance("CASE-1", cwd, randomUUID(), "ambiguous", activeWriters("CASE-1", cwd), () => true),
				/multiple active/i,
			);
		} finally {
			await second();
		}
		assert.equal(seen.length, 1);
	} finally {
		await stop();
	}
	await assert.rejects(
		sendGuidance("CASE-1", cwd, randomUUID(), "late", activeWriters("CASE-1", cwd), () => true),
		/No active/,
	);
});
