import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
	act,
	cleanup,
	fireEvent,
	render,
	screen,
	waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGate } from "@/components/auth-gate";
import { fetchCurrentUser, login, logout } from "@/lib/api";
import { ApiError } from "@/lib/errors";

vi.mock("@/lib/api", () => ({
	fetchCurrentUser: vi.fn(),
	login: vi.fn(),
	logout: vi.fn(),
	register: vi.fn(),
}));

function renderGate() {
	const client = new QueryClient({
		defaultOptions: { queries: { retry: false } },
	});
	const result = render(
		<QueryClientProvider client={client}>
			<AuthGate>
				<p>Private workspace</p>
			</AuthGate>
		</QueryClientProvider>,
	);
	return { ...result, client };
}

describe("AuthGate", () => {
	afterEach(() => cleanup());
	beforeEach(() => {
		vi.mocked(fetchCurrentUser).mockRejectedValue(
			new ApiError("Unauthorized", 401),
		);
	});

	it("keeps protected content hidden until login, then signs out", async () => {
		renderGate();
		await screen.findByRole("heading", { name: "Sign in to EvidentRAG" });
		expect(screen.queryByText("Private workspace")).not.toBeInTheDocument();
		vi.mocked(login).mockResolvedValue({ username: "alice" });
		fireEvent.change(screen.getByLabelText("Username"), {
			target: { value: "alice" },
		});
		fireEvent.change(screen.getByLabelText("Password"), {
			target: { value: "secret" },
		});
		fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
		expect(await screen.findByText("Private workspace")).toBeInTheDocument();
		vi.mocked(logout).mockResolvedValue();
		fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
		await waitFor(() =>
			expect(
				screen.getByRole("heading", { name: "Sign in to EvidentRAG" }),
			).toBeInTheDocument(),
		);
	});

	it("clears private UI and caches when the shared session expires on focus", async () => {
		vi.mocked(fetchCurrentUser).mockResolvedValue({ username: "alice" });
		const { client } = renderGate();
		expect(await screen.findByText("Private workspace")).toBeInTheDocument();
		client.setQueryData(["private"], "alice data");
		vi.mocked(fetchCurrentUser).mockRejectedValue(
			new ApiError("Unauthorized", 401),
		);

		fireEvent.focus(window);

		await screen.findByRole("heading", { name: "Sign in to EvidentRAG" });
		expect(screen.queryByText("Private workspace")).not.toBeInTheDocument();
		expect(client.getQueryData(["private"])).toBeUndefined();
	});

	it("clears account data on cross-tab account change", async () => {
		vi.mocked(fetchCurrentUser).mockResolvedValue({ username: "alice" });
		const { client } = renderGate();
		expect(await screen.findByText("Private workspace")).toBeInTheDocument();
		client.setQueryData(["private"], "alice data");
		vi.mocked(fetchCurrentUser).mockResolvedValue({ username: "bob" });

		fireEvent.focus(window);

		expect(await screen.findByText("bob")).toBeInTheDocument();
		expect(client.getQueryData(["private"])).toBeUndefined();
	});

	it("ignores a stale initial session response after focus revalidation", async () => {
		let resolveInitial!: (user: { username: string }) => void;
		const initial = new Promise<{ username: string }>((resolve) => {
			resolveInitial = resolve;
		});
		vi.mocked(fetchCurrentUser)
			.mockReturnValueOnce(initial)
			.mockResolvedValueOnce({ username: "bob" });
		renderGate();

		fireEvent.focus(window);
		expect(await screen.findByText("bob")).toBeInTheDocument();
		await act(async () => resolveInitial({ username: "alice" }));

		expect(screen.queryByText("alice")).not.toBeInTheDocument();
		expect(screen.getByText("bob")).toBeInTheDocument();
	});

	it("ignores a stale focus check after login succeeds", async () => {
		let finishLogin!: (user: { username: string }) => void;
		let failFocus!: (error: Error) => void;
		vi.mocked(login).mockReturnValueOnce(
			new Promise((resolve) => {
				finishLogin = resolve;
			}),
		);
		renderGate();
		await screen.findByRole("heading", { name: "Sign in to EvidentRAG" });
		fireEvent.change(screen.getByLabelText("Username"), {
			target: { value: "alice" },
		});
		fireEvent.change(screen.getByLabelText("Password"), {
			target: { value: "secret" },
		});
		fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
		vi.mocked(fetchCurrentUser).mockReturnValueOnce(
			new Promise((_resolve, reject) => {
				failFocus = reject;
			}),
		);
		fireEvent.focus(window);
		await act(async () => finishLogin({ username: "alice" }));
		await act(async () => failFocus(new ApiError("Unauthorized", 401)));
		expect(screen.getByText("Private workspace")).toBeInTheDocument();
	});

	it("ignores a stale focus check after logout succeeds", async () => {
		let finishLogout!: () => void;
		let finishFocus!: (user: { username: string }) => void;
		vi.mocked(fetchCurrentUser).mockResolvedValueOnce({ username: "alice" });
		vi.mocked(logout).mockReturnValueOnce(
			new Promise((resolve) => {
				finishLogout = resolve;
			}),
		);
		renderGate();
		await screen.findByText("Private workspace");
		fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
		vi.mocked(fetchCurrentUser).mockReturnValueOnce(
			new Promise((resolve) => {
				finishFocus = resolve;
			}),
		);
		fireEvent.focus(window);
		await act(async () => finishLogout());
		await act(async () => finishFocus({ username: "alice" }));
		expect(screen.queryByText("Private workspace")).not.toBeInTheDocument();
		expect(
			screen.getByRole("heading", { name: "Sign in to EvidentRAG" }),
		).toBeInTheDocument();
	});
});
