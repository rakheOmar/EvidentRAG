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
import { AuthGate, useAuthAccount } from "@/components/auth-gate";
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
			<AuthGate>
				<>
					{children}
					<AuthActions />
				</>
			</AuthGate>
		</QueryClientProvider>,
	);
	return { ...result, client };
}

async function renderSignup() {
	renderGate();
	fireEvent.click(
		await screen.findByRole("button", { name: "Create account" }),
	);
	await screen.findByRole("heading", { name: "Sign up to EvidentRAG" });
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

function AuthActions() {
	const account = useAuthAccount();
	return account ? (
		<>
			<span>{account.username}</span>
			<button disabled={account.busy} onClick={account.signOut} type="button">
				Sign out
			</button>
		</>
	) : null;
}

describe("AuthGate", () => {
	afterEach(() => {
		cleanup();
		vi.restoreAllMocks();
	});
	beforeEach(() => {
		vi.resetAllMocks();
		vi.mocked(fetchCurrentUser).mockRejectedValue(
			new ApiError("Unauthorized", 401),
		);
	});

	it("gives the authenticated workspace the remaining viewport height", async () => {
		vi.mocked(fetchCurrentUser).mockResolvedValue({ username: "alice" });
		renderGate();
		const workspace = await screen.findByText("Private workspace");
		expect(workspace.parentElement).toHaveClass("min-h-0", "flex-1");
		expect(workspace.parentElement?.parentElement).toHaveClass(
			"h-full",
			"flex-col",
		);
	});

	it("keeps protected content hidden until login, then signs out", async () => {
		const storageWrite = vi.spyOn(Storage.prototype, "setItem");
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
		expect(storageWrite).toHaveBeenCalledWith(
			"evidentrag-auth-change",
			expect.any(String),
		);
		vi.mocked(logout).mockResolvedValue();
		fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
		await waitFor(() =>
			expect(
				screen.getByRole("heading", { name: "Sign in to EvidentRAG" }),
			).toBeInTheDocument(),
		);
		expect(storageWrite).toHaveBeenCalledTimes(2);
		storageWrite.mockRestore();
	});

	it("clears errors and conceals passwords when switching modes without submitting", async () => {
		await renderSignup();
		fireEvent.change(screen.getByLabelText("Username"), {
			target: { value: "alice" },
		});
		const password = screen.getByLabelText("Password");
		expect(password).toHaveAttribute("autocomplete", "new-password");
		fireEvent.change(password, { target: { value: "short" } });
		fireEvent.click(screen.getByRole("button", { name: "Show password" }));
		expect(password).toHaveAttribute("type", "text");
		fireEvent.click(screen.getByRole("button", { name: "Hide password" }));
		expect(password).toHaveAttribute("type", "password");
		fireEvent.click(screen.getByRole("button", { name: "Create account" }));
		await screen.findByRole("alert");

		fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
		await screen.findByRole("heading", { name: "Sign in to EvidentRAG" });
		expect(screen.queryByRole("alert")).not.toBeInTheDocument();
		expect(screen.getByLabelText("Password")).toHaveValue("");
		expect(screen.getByLabelText("Password")).toHaveAttribute(
			"autocomplete",
			"current-password",
		);
		expect(login).not.toHaveBeenCalled();
		expect(register).not.toHaveBeenCalled();
	});

	it("announces successful registration without sending account details", async () => {
		const storageWrite = vi.spyOn(Storage.prototype, "setItem");
		vi.mocked(register).mockResolvedValue({ username: "alice" });
		await renderSignup();
		fireEvent.change(screen.getByLabelText("Username"), {
			target: { value: "alice" },
		});
		fireEvent.change(screen.getByLabelText("Password"), {
			target: { value: "long-enough-password" },
		});
		fireEvent.click(screen.getByRole("button", { name: "Create account" }));

		expect(await screen.findByText("Private workspace")).toBeInTheDocument();
		expect(storageWrite).toHaveBeenCalledWith(
			"evidentrag-auth-change",
			expect.any(String),
		);
		expect(storageWrite.mock.calls[0]?.[1]).not.toContain("alice");
		expect(storageWrite.mock.calls[0]?.[1]).not.toContain(
			"long-enough-password",
		);
	});

	it("validates registration username and password before calling the API", async () => {
		await renderSignup();
		expect(
			screen.getByText(
				"Username: 3–32 letters, numbers, periods, underscores, or hyphens.",
			),
		).toBeVisible();
		expect(screen.getByText("Password: 12–1024 characters.")).toBeVisible();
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

	it("allows valid registration", async () => {
		vi.mocked(register).mockResolvedValue({ username: "valid_user-1" });
		await renderSignup();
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
		await renderSignup();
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

		fireEvent(document, new Event("visibilitychange"));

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

		fireEvent(document, new Event("visibilitychange"));

		expect(await screen.findByText("bob")).toBeInTheDocument();
		expect(client.getQueryData(["private"])).toBeUndefined();
	});

	it("conceals the workspace immediately on a cross-window auth change", async () => {
		vi.mocked(fetchCurrentUser).mockResolvedValueOnce({ username: "alice" });
		const { client } = renderGate();
		expect(await screen.findByText("Private workspace")).toBeInTheDocument();
		client.setQueryData(["private"], "alice data");
		let finishCheck!: (user: { username: string }) => void;
		vi.mocked(fetchCurrentUser).mockReturnValueOnce(
			new Promise((resolve) => {
				finishCheck = resolve;
			}),
		);

		fireEvent(
			window,
			new StorageEvent("storage", {
				key: "evidentrag-auth-change",
				newValue: "change-signal",
			}),
		);

		expect(screen.getByText("Private workspace")).not.toBeVisible();
		expect(screen.getByRole("status")).toHaveTextContent("Restoring session");
		expect(client.getQueryData(["private"])).toBeUndefined();
		await act(async () => finishCheck({ username: "bob" }));
		expect(screen.getByText("bob")).toBeInTheDocument();
	});

	it("ignores a stale visibility check after a cross-window auth change", async () => {
		vi.mocked(fetchCurrentUser).mockResolvedValueOnce({ username: "alice" });
		renderGate();
		expect(await screen.findByText("Private workspace")).toBeInTheDocument();
		let finishStaleCheck!: (user: { username: string }) => void;
		vi.mocked(fetchCurrentUser).mockReturnValueOnce(
			new Promise((resolve) => {
				finishStaleCheck = resolve;
			}),
		);
		fireEvent(document, new Event("visibilitychange"));
		vi.mocked(fetchCurrentUser).mockResolvedValueOnce({ username: "bob" });

		fireEvent(
			window,
			new StorageEvent("storage", {
				key: "evidentrag-auth-change",
				newValue: "change-signal",
			}),
		);
		expect(await screen.findByText("bob")).toBeInTheDocument();
		await act(async () => finishStaleCheck({ username: "alice" }));

		expect(screen.queryByText("alice")).not.toBeInTheDocument();
		expect(screen.getByText("bob")).toBeInTheDocument();
	});

	it("does not revalidate on browser-chrome focus but does on visibility return", async () => {
		vi.mocked(fetchCurrentUser).mockResolvedValueOnce({ username: "alice" });
		renderGate();
		expect(await screen.findByText("Private workspace")).toBeInTheDocument();
		vi.mocked(fetchCurrentUser).mockResolvedValueOnce({ username: "bob" });

		fireEvent.focus(window);
		expect(fetchCurrentUser).toHaveBeenCalledTimes(1);
		expect(screen.getByText("alice")).toBeInTheDocument();

		fireEvent(document, new Event("visibilitychange"));
		expect(await screen.findByText("bob")).toBeInTheDocument();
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

		fireEvent(document, new Event("visibilitychange"));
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

		fireEvent(document, new Event("visibilitychange"));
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

		fireEvent(document, new Event("visibilitychange"));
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

		fireEvent(document, new Event("visibilitychange"));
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
		fireEvent(document, new Event("visibilitychange"));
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
		fireEvent(document, new Event("visibilitychange"));
		await act(async () => finishLogout());
		await act(async () => finishFocus({ username: "alice" }));
		expect(screen.queryByText("Private workspace")).not.toBeInTheDocument();
		expect(
			screen.getByRole("heading", { name: "Sign in to EvidentRAG" }),
		).toBeInTheDocument();
	});
});
