import { createHash, randomUUID } from "node:crypto";
import { lstatSync, mkdirSync, readdirSync, realpathSync } from "node:fs";
import { connect, createServer, type Socket } from "node:net";
import { join } from "node:path";

// Keep socket names below macOS's sockaddr_un limit even for deeply nested worktrees.
function address(ticket: string, cwd: string, create = false) {
	const uid = process.getuid!();
	const dir = `/tmp/pi-writer-guidance-${uid}`;
	if (create) mkdirSync(dir, { recursive: true, mode: 0o700 });
	const st = lstatSync(dir);
	if (!st.isDirectory() || st.uid !== uid || st.mode & 0o077) throw new Error("Unsafe guidance directory");
	const key =
		createHash("sha256")
			.update(JSON.stringify([ticket, realpathSync(cwd)]))
			.digest("hex")
			.slice(0, 24) + "-";
	return { dir, key };
}

function frame(socket: Socket): Promise<string> {
	return new Promise((resolve, reject) => {
		let bytes = Buffer.alloc(0);
		const timer = setTimeout(() => socket.destroy(new Error("Writer did not respond")), 3000);
		socket.once("close", () => {
			clearTimeout(timer);
			reject(new Error("Writer disconnected"));
		});
		socket.once("error", reject);
		socket.on("data", (chunk: Buffer) => {
			bytes = Buffer.concat([bytes, chunk]);
			if (bytes.length > 32768) {
				socket.destroy(new Error("Guidance exceeds frame limit"));
				return;
			}
			const end = bytes.indexOf(10);
			if (end >= 0) {
				socket.pause();
				resolve(bytes.subarray(0, end).toString());
			}
		});
	});
}

export async function openWriter(ticket: string, cwd: string, deliver: (text: string) => Promise<void>) {
	const { dir, key } = address(ticket, cwd, true);
	const path = join(dir, key + randomUUID());
	const seen = new Map<string, Promise<void>>();
	let active = true;
	const server = createServer((socket) => {
		void (async () => {
			try {
				const value = JSON.parse(await frame(socket));
				if (!active) throw new Error("Writer ended");
				if (value === "ping") {
					socket.end("live\n");
					return;
				}
				const { id, text } = value;
				if (
					typeof id !== "string" ||
					!/^[a-f0-9-]{36}$/.test(id) ||
					typeof text !== "string" ||
					!text.trim() ||
					Buffer.byteLength(text) > 4096
				)
					throw new Error("Invalid guidance");
				let delivery = seen.get(id);
				if (!delivery) {
					if (seen.size >= 256) throw new Error("Attempt guidance limit reached");
					delivery = deliver(text);
					seen.set(id, delivery);
				}
				await delivery;
				socket.end("received\n");
			} catch {
				socket.end("not accepted\n");
			}
		})();
	});
	await new Promise<void>((resolve, reject) => {
		server.once("error", reject);
		server.listen(path, resolve);
	});
	return async () => {
		active = false;
		await new Promise<void>((resolve) => server.close(() => resolve()));
	};
}

async function ask(path: string, value: unknown) {
	const socket = connect(path);
	try {
		const response = frame(socket);
		socket.write(JSON.stringify(value) + "\n");
		return await response;
	} finally {
		socket.destroy();
	}
}

export async function activeWriters(ticket: string, cwd: string) {
	let paths: string[];
	try {
		const { dir, key } = address(ticket, cwd);
		paths = readdirSync(dir)
			.filter((name) => name.startsWith(key))
			.map((name) => join(dir, name));
	} catch (err) {
		if ((err as NodeJS.ErrnoException).code === "ENOENT") return [];
		throw err;
	}
	return (
		await Promise.all(
			paths.map(async (path) => {
				try {
					if ((await ask(path, "ping")) !== "live") throw new Error("Unknown writer state");
					return path;
				} catch (err) {
					if (["ECONNREFUSED", "ENOENT"].includes((err as NodeJS.ErrnoException).code ?? "")) return null;
					throw err;
				}
			}),
		)
	).filter((path) => path !== null);
}
function single(live: string[]) {
	if (!live.length) throw new Error("No active guidance-enabled implementation writer for this ticket");
	if (live.length !== 1) throw new Error("Multiple active writers; guidance was not broadcast");
	return live[0];
}

export async function sendGuidance(
	ticket: string,
	cwd: string,
	id: string,
	text: string,
	expected: Promise<string[]>,
	current: () => boolean,
) {
	if (!text.trim() || Buffer.byteLength(text) > 4096) throw new Error("Guidance must be 1–4096 bytes");
	const target = single(await expected);
	if (single(await activeWriters(ticket, cwd)) !== target || !current())
		throw new Error("Writer or instruction changed; guidance was not sent");
	let reply: string;
	try {
		reply = await ask(target, { id, text });
	} catch {
		throw new Error("Delivery unconfirmed; do not replay this instruction");
	}
	if (reply !== "received") throw new Error("Writer did not accept the guidance");
}
