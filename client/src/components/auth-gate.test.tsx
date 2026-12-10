import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
	act,
	cleanup,
	fireEvent,
	render,
	screen,
	waitFor,
} from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthGate } from "@/components/auth-gate";
import { fetchCurrentUser, login, logout, register } from "@/lib/api";
import { ApiError } from "@/lib/errors";

vi.mock("@/lib/api", () => ({
	fetchCurrentUser: vi.fn(),
	login: vi.fn(),
	logout: vi.fn(),
	register: vi.fn(),
}));

function renderGate(children = <p>Private workspace</p>) {
	const client = new QueryClient({
		defaultOptions: { queries: { retry: false } },
	});
	const result = render(
		<QueryClientProvider client={client}>
			<AuthGate>{children}</AuthGate>
		</QueryClientProvider>,
	);
	return { ...result, client };
}

function DraftWorkspace() {
	const [draft, setDraft] = useState("");
	return (
		<label>
			Draft
			<input value={draft} onChange={(event) => setDraft(event.target.value)} />
		</label>
	);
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

	it("validates registration username and password before calling the API", async () => {
		renderGate();
		await screen.findByRole("heading", { name: "Sign in to EvidentRAG" });
		expect(screen.getByText(/To create an account:/)).toHaveTextContent(
			"username must be 3–32 characters using only letters, numbers, periods, underscores, or hyphens; password must be 12–1024 characters",
		);
		fireEvent.change(screen.getByLabelText("Username"), {
			target: { value: "bad name" },
		});
		fireEvent.change(screen.getByLabelText("Password"), {
			target: { value: "short" },
		});
		fireEvent.click(screen.getByRole("button", { name: "Create account" }));
		expect(await screen.findByRole("alert")).toHaveTextContent(
			"Username must be 3–32 characters",
		);
		expect(register).not.toHaveBeenCalled();
		expect(screen.getByRole("alert").textContent).not.toContain("short");

		fireEvent.change(screen.getByLabelText("Username"), {
			target: { value: "valid_user-1" },
		});
		fireEvent.click(screen.getByRole("button", { name: "Create account" }));
		expect(await screen.findByRole("alert")).toHaveTextContent(
			"Password must be between 12 and 1024 characters",
		);
		expect(register).not.toHaveBeenCalled();
	});

	it("allows valid registration and login with an existing short password", async () => {
		vi.mocked(register).mockResolvedValue({ username: "valid_user-1" });
		renderGate();
		await screen.findByRole("heading", { name: "Sign in to EvidentRAG" });
		fireEvent.change(screen.getByLabelText("Username"), {
			target: { value: "valid_user-1" },
		});
		fireEvent.change(screen.getByLabelText("Password"), {
			target: { value: "long-enough-password" },
		});
		fireEvent.click(screen.getByRole("button", { name: "Create account" }));
		expect(await screen.findByText("Private workspace")).toBeInTheDocument();
		expect(register).toHaveBeenCalledWith(
			"valid_user-1",
			"long-enough-password",
		);
	});

	it("does not impose registration password length on login", async () => {
		vi.mocked(login).mockResolvedValue({ username: "alice" });
		renderGate();
		await screen.findByRole("heading", { name: "Sign in to EvidentRAG" });
		fireEvent.change(screen.getByLabelText("Username"), {
			target: { value: "alice" },
		});
		fireEvent.change(screen.getByLabelText("Password"), {
			target: { value: "old" },
		});
		fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
		expect(await screen.findByText("Private workspace")).toBeInTheDocument();
		expect(login).toHaveBeenCalledWith("alice", "old");
	});

	it("counts Unicode characters consistently with registration validation", async () => {
		vi.mocked(register).mockClear();
		renderGate();
		await screen.findByRole("heading", { name: "Sign in to EvidentRAG" });
		fireEvent.change(screen.getByLabelText("Username"), {
			target: { value: "alice" },
		});
		fireEvent.change(screen.getByLabelText("Password"), {
			target: { value: "😀".repeat(6) },
		});
		fireEvent.click(screen.getByRole("button", { name: "Create account" }));
		expect(await screen.findByRole("alert")).toHaveTextContent(
			"Password must be between 12 and 1024 characters",
		);
		expect(register).not.toHaveBeenCalled();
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

	it("retains the mounted workspace and draft while same-account focus revalidates", async () => {
		vi.mocked(fetchCurrentUser).mockResolvedValue({ username: "alice" });
		renderGate(<DraftWorkspace />);
		const draft = await screen.findByLabelText("Draft");
		fireEvent.change(draft, { target: { value: "unsaved work" } });
		let finishCheck!: (user: { username: string }) => void;
		vi.mocked(fetchCurrentUser).mockReturnValueOnce(
			new Promise((resolve) => {
				finishCheck = resolve;
			}),
		);

		fireEvent.focus(window);
		expect(screen.getByRole("status")).toHaveTextContent("Restoring session");
		expect(draft).not.toBeVisible();
		await act(async () => finishCheck({ username: "alice" }));

		expect(screen.getByLabelText("Draft")).toBe(draft);
		expect(draft).toHaveValue("unsaved work");
		expect(draft).toBeVisible();
	});

	it("discards the mounted workspace and draft when focus changes accounts", async () => {
		vi.mocked(fetchCurrentUser).mockResolvedValue({ username: "alice" });
		renderGate(<DraftWorkspace />);
		const draft = await screen.findByLabelText("Draft");
		fireEvent.change(draft, { target: { value: "alice draft" } });
		vi.mocked(fetchCurrentUser).mockResolvedValueOnce({ username: "bob" });

		fireEvent.focus(window);
		await screen.findByText("bob");

		const replacementDraft = screen.getByLabelText("Draft");
		expect(replacementDraft).not.toBe(draft);
		expect(replacementDraft).toHaveValue("");
	});

	it("keeps drafts concealed through transient focus failures and restores them on retry", async () => {
		vi.mocked(fetchCurrentUser).mockResolvedValue({ username: "alice" });
		renderGate(<DraftWorkspace />);
		const draft = await screen.findByLabelText("Draft");
		fireEvent.change(draft, { target: { value: "unsaved work" } });
		vi.mocked(fetchCurrentUser).mockRejectedValueOnce(
			new ApiError("Service unavailable", 503),
		);

		fireEvent.focus(window);
		const retry = await screen.findByRole("button", { name: "Retry" });
		expect(screen.getByRole("alert")).toHaveTextContent("Service unavailable");
		expect(draft).not.toBeVisible();

		vi.mocked(fetchCurrentUser).mockResolvedValueOnce({ username: "alice" });
		fireEvent.click(retry);
		await waitFor(() => expect(draft).toBeVisible());
		expect(screen.getByLabelText("Draft")).toBe(draft);
		expect(draft).toHaveValue("unsaved work");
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
