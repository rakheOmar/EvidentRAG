import { useQueryClient } from "@tanstack/react-query";
import {
	createContext,
	type FormEvent,
	type ReactNode,
	useContext,
	useEffect,
	useRef,
	useState,
} from "react";
import {
	type AuthenticatedUser,
	fetchCurrentUser,
	login,
	logout,
	register,
} from "@/lib/api";
import { asAppError } from "@/lib/errors";
import { clearMessageEvidence } from "@/lib/evidence-store";
import { clearMessageSegments } from "@/lib/segments-store";

const AUTH_CHANGE_STORAGE_KEY = "evidentrag-auth-change";

function announceAuthChange() {
	try {
		// The value is only a change signal; never put identity or credentials here.
		localStorage.setItem(AUTH_CHANGE_STORAGE_KEY, crypto.randomUUID());
	} catch {
		// Storage can be unavailable (for example, in restricted browser modes).
		// Visibility revalidation remains the fallback for those environments.
	}
}

export function AuthGate({ children }: { children: ReactNode }) {
	const queryClient = useQueryClient();
	const identityCheck = useRef(0);
	const [user, setUser] = useState<AuthenticatedUser | null>(null);
	const [restoring, setRestoring] = useState(true);
	const [busy, setBusy] = useState(false);
	const [error, setError] = useState("");
	const [focusValidationFailed, setFocusValidationFailed] = useState(false);

	function clearPrivateState() {
		queryClient.clear();
		clearMessageEvidence();
		clearMessageSegments();
	}

	useEffect(() => {
		let active = true;
		const check = ++identityCheck.current;
		fetchCurrentUser()
			.then((current) => {
				if (active && check === identityCheck.current) setUser(current);
			})
			.catch((cause: unknown) => {
				if (
					active &&
					check === identityCheck.current &&
					asAppError(cause).status !== 401
				) {
					setError(asAppError(cause).message);
				}
			})
			.finally(() => {
				if (active && check === identityCheck.current) setRestoring(false);
			});
		return () => {
			active = false;
		};
	}, []);

	useEffect(() => {
		async function validateSession() {
			const check = ++identityCheck.current;
			setRestoring(true);
			setError("");
			setFocusValidationFailed(false);
			try {
				const current = await fetchCurrentUser();
				if (check !== identityCheck.current) return;
				if (user?.username !== current.username) clearPrivateState();
				setUser(current);
			} catch (cause) {
				if (check !== identityCheck.current) return;
				const failure = asAppError(cause);
				if (failure.status === 401) {
					clearPrivateState();
					setUser(null);
				} else {
					setFocusValidationFailed(true);
					setError(failure.message);
				}
			} finally {
				if (check === identityCheck.current) setRestoring(false);
			}
		}

		// DevTools and other browser chrome can focus the window without the
		// document being backgrounded. Revalidate when the page becomes visible
		// instead, which still catches account/session changes from other tabs.
		function handleVisibilityChange() {
			if (document.visibilityState === "visible") void validateSession();
		}
		function handleStorage(event: StorageEvent) {
			if (event.key !== AUTH_CHANGE_STORAGE_KEY || event.newValue === null) {
				return;
			}
			// Conceal and discard the old account before checking the shared cookie.
			// Incrementing the epoch invalidates any older validation response.
			identityCheck.current += 1;
			clearPrivateState();
			setRestoring(true);
			void validateSession();
		}
		document.addEventListener("visibilitychange", handleVisibilityChange);
		window.addEventListener("storage", handleStorage);
		return () => {
			document.removeEventListener("visibilitychange", handleVisibilityChange);
			window.removeEventListener("storage", handleStorage);
		};
	}, [queryClient, user]);

	async function submit(event: FormEvent<HTMLFormElement>) {
		event.preventDefault();
		const data = new FormData(event.currentTarget);
		const username = String(data.get("username") ?? "");
		const password = String(data.get("password") ?? "");
		const submitter = (event.nativeEvent as SubmitEvent).submitter;
		const action =
			submitter instanceof HTMLButtonElement ? submitter.value : "login";
		setError("");
		if (action === "register") {
			if (
				username.length < 3 ||
				username.length > 32 ||
				!/^[A-Za-z0-9._-]+$/.test(username)
			) {
				setError(
					"Username must be 3–32 characters and use only letters, numbers, periods, underscores, or hyphens.",
				);
				return;
			}
			const passwordLength = Array.from(password).length;
			if (passwordLength < 12 || passwordLength > 1024) {
				setError("Password must be between 12 and 1024 characters.");
				return;
			}
		}
		setBusy(true);
		identityCheck.current += 1;
		try {
			const authenticated =
				action === "register"
					? await register(username, password)
					: await login(username, password);
			identityCheck.current += 1;
			setRestoring(false);
			clearPrivateState();
			setUser(authenticated);
			announceAuthChange();
		} catch (cause) {
			setError(asAppError(cause).message);
		} finally {
			setBusy(false);
		}
	}

	async function signOut() {
		setBusy(true);
		identityCheck.current += 1;
		setError("");
		try {
			await logout();
			identityCheck.current += 1;
			setRestoring(false);
			setUser(null);
			clearPrivateState();
			announceAuthChange();
		} catch (cause) {
			setError(asAppError(cause).message);
		} finally {
			setBusy(false);
		}
	}

	if (restoring && !user) return <p role="status">Restoring session…</p>;
	if (!user) {
		return (
			<main className="relative flex min-h-screen items-center justify-center overflow-hidden bg-[#101112] px-5 py-12 text-[#f5f5f3]">
				<div
					aria-hidden="true"
					className="pointer-events-none absolute inset-0 bg-[radial-gradient(ellipse_at_50%_0%,rgba(255,255,255,0.08),transparent_55%)]"
				/>
				<section className="relative w-full max-w-[420px] rounded-xl border border-white/10 bg-[#171819] p-7 shadow-2xl shadow-black/30 sm:p-9">
					<a
						className="mb-9 inline-flex items-center gap-2 text-sm font-semibold tracking-tight text-white"
						href="/"
					>
						<span
							aria-hidden="true"
							className="grid size-7 place-items-center rounded-md bg-white text-sm font-bold text-[#171819]"
						>
							E
						</span>
						EvidentRAG
					</a>
					<h1 className="mb-2 text-2xl font-semibold tracking-tight">
						Sign in to EvidentRAG
					</h1>
					<p className="mb-7 text-sm leading-6 text-white/55">
						Access your workspace or create an account to get started.
					</p>
					<p className="sr-only" id="signup-requirements">
						To create an account: username must be 3–32 characters using only
						letters, numbers, periods, underscores, or hyphens; password must be
						12–1024 characters.
					</p>
					<form className="flex flex-col gap-5" onSubmit={submit}>
						<label className="flex flex-col gap-2 text-sm font-medium text-white/80">
							Username
							<input
								autoComplete="username"
								className="h-11 w-full rounded-md border border-white/15 bg-[#101112] px-3 text-sm text-white outline-none transition placeholder:text-white/35 focus:border-white/45 focus:ring-2 focus:ring-white/10"
								name="username"
								required
							/>
						</label>
						<label className="flex flex-col gap-2 text-sm font-medium text-white/80">
							Password
							<input
								autoComplete="current-password"
								className="h-11 w-full rounded-md border border-white/15 bg-[#101112] px-3 text-sm text-white outline-none transition placeholder:text-white/35 focus:border-white/45 focus:ring-2 focus:ring-white/10"
								name="password"
								required
								type="password"
							/>
						</label>
						<div className="mt-1 flex flex-col gap-3">
							<button
								className="h-11 rounded-md bg-white px-4 text-sm font-semibold text-[#111] transition hover:bg-white/90 disabled:cursor-wait disabled:opacity-60"
								disabled={busy}
								name="action"
								type="submit"
								value="login"
							>
								Sign in
							</button>
							<button
								className="h-11 rounded-md border border-white/15 bg-white/[0.03] px-4 text-sm font-medium text-white transition hover:bg-white/[0.08] disabled:cursor-wait disabled:opacity-60"
								disabled={busy}
								name="action"
								type="submit"
								value="register"
							>
								Create account
							</button>
						</div>
					</form>
					{error && (
						<p
							className="mt-5 rounded-md border border-red-400/25 bg-red-400/10 px-3 py-2 text-sm text-red-200"
							role="alert"
						>
							{error}
						</p>
					)}
					<p className="mt-7 border-t border-white/10 pt-5 text-xs leading-5 text-white/45">
						Username: 3–32 letters, numbers, periods, underscores, or hyphens.
						Password: 12–1024 characters.
					</p>
				</section>
			</main>
		);
	}

	return (
		<AuthAccountContext.Provider
			value={{ username: user.username, signOut, busy }}
		>
			<div className="flex h-full flex-col" key={user.username}>
				{(restoring || focusValidationFailed) && (
					<div role="status">
						<p>
							{focusValidationFailed
								? "Could not verify session."
								: "Restoring session…"}
						</p>
						{focusValidationFailed && (
							<>
								{error && <p role="alert">{error}</p>}
								<button
									onClick={() =>
										document.dispatchEvent(new Event("visibilitychange"))
									}
									type="button"
								>
									Retry
								</button>
							</>
						)}
					</div>
				)}
				<div
					aria-hidden={restoring || focusValidationFailed}
					className="flex h-full min-h-0 flex-col"
					style={
						restoring || focusValidationFailed ? { display: "none" } : undefined
					}
				>
					{error && <p role="alert">{error}</p>}
					<div className="min-h-0 flex-1">{children}</div>
				</div>
			</div>
		</AuthAccountContext.Provider>
	);
}

export const AuthAccountContext = createContext<{
	username: string;
	signOut: () => void;
	busy: boolean;
} | null>(null);

export function useAuthAccount() {
	return useContext(AuthAccountContext);
}
