import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AuthAccountContext } from "@/components/auth-gate";
import {
	AccountNavigation,
	SidebarStateProvider,
	useSidebarState,
} from "@/components/chat/chat-sidebar";

const SIDEBAR_STORAGE_KEY = "evidentrag:sidebar-collapsed";

function SidebarStateProbe() {
	const { collapsed, setCollapsed } = useSidebarState();
	return (
		<button onClick={() => setCollapsed((current) => !current)} type="button">
			{collapsed ? "collapsed" : "expanded"}
		</button>
	);
}

beforeEach(() => {
	window.localStorage.clear();
});

afterEach(() => {
	cleanup();
});

it("restores the collapsed sidebar state from the previous session", () => {
	window.localStorage.setItem(SIDEBAR_STORAGE_KEY, "true");

	render(
		<SidebarStateProvider>
			<SidebarStateProbe />
		</SidebarStateProvider>,
	);

	expect(screen.getByText("collapsed")).toBeInTheDocument();
});

it("persists sidebar changes for the next session", () => {
	render(
		<SidebarStateProvider>
			<SidebarStateProbe />
		</SidebarStateProvider>,
	);

	fireEvent.click(screen.getByRole("button", { name: "expanded" }));

	expect(window.localStorage.getItem(SIDEBAR_STORAGE_KEY)).toBe("true");
});

it("shows the username when expanded and only an avatar when collapsed", () => {
	const account = { username: "alice", signOut: vi.fn(), busy: false };
	const { rerender } = render(
		<AuthAccountContext.Provider value={account}>
			<AccountNavigation />
		</AuthAccountContext.Provider>,
	);
	expect(screen.getByText("alice")).toBeInTheDocument();

	rerender(
		<AuthAccountContext.Provider value={account}>
			<AccountNavigation collapsed />
		</AuthAccountContext.Provider>,
	);
	expect(screen.queryByText("alice")).not.toBeInTheDocument();
	expect(
		screen.getByRole("button", { name: "Account: alice" }),
	).toBeInTheDocument();
});

it("offers accessible sign out from the account menu", async () => {
	const signOut = vi.fn();
	render(
		<AuthAccountContext.Provider
			value={{ username: "alice", signOut, busy: false }}
		>
			<AccountNavigation />
		</AuthAccountContext.Provider>,
	);
	fireEvent.click(screen.getByRole("button", { name: "Account: alice" }));
	fireEvent.click(await screen.findByRole("menuitem", { name: "Sign out" }));
	expect(signOut).toHaveBeenCalledOnce();
});
