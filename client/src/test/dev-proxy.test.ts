import { createServer as createHttpServer } from "node:http";
import type { AddressInfo } from "node:net";
import { createServer } from "vite";
import { afterEach, expect, test } from "vitest";

test("the development server forwards API requests to the configured backend", async () => {
	const backend = createHttpServer((_request, response) => {
		response.end("backend reached");
	});
	await new Promise<void>((resolve) => backend.listen(0, "127.0.0.1", resolve));
	const port = (backend.address() as AddressInfo).port;
	process.env.VITE_PROXY_TARGET = `http://127.0.0.1:${port}`;
	const vite = await createServer({
		server: { host: "127.0.0.1", port: 0 },
	});
	try {
		await vite.listen();
		const vitePort = (vite.httpServer?.address() as AddressInfo).port;
		const response = await fetch(`http://127.0.0.1:${vitePort}/api/probe`);
		expect(await response.text()).toBe("backend reached");
	} finally {
		await vite.close();
		await new Promise<void>((resolve, reject) =>
			backend.close((error) => (error ? reject(error) : resolve())),
		);
	}
});

afterEach(() => {
	delete process.env.VITE_PROXY_TARGET;
});
