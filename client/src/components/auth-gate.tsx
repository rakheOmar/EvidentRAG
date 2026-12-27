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
const inputClassName =
	"h-8 w-full rounded-[6px] bg-[#161616] px-2 font-[440] shadow-[0_-0.5px_0_rgb(255_255_255/0.06),0_0_0_0.5px_rgb(255_255_255/0.16)] outline-none placeholder:text-[#808080] focus:ring-1 focus:ring-[#6688dd]";

function PasswordField({ signup }: { signup: boolean }) {
	const [visible, setVisible] = useState(false);

	return (
		<div>
			<label className="mb-2 block font-[530]" htmlFor="auth-password">
				Password
			</label>
			<div className="relative">
				<input
					aria-describedby={signup ? "password-requirements" : undefined}
					autoComplete={signup ? "new-password" : "current-password"}
					className={`${inputClassName} pr-14`}
					id="auth-password"
					name="password"
					placeholder="••••••••••••"
					required
					type={visible ? "text" : "password"}
				/>
				<button
					aria-label={visible ? "Hide password" : "Show password"}
					className="absolute inset-y-0 right-0 px-3 text-xs font-[530] text-[#aeaeae] hover:text-white"
					onClick={() => setVisible(!visible)}
					type="button"
				>
					{visible ? "Hide" : "Show"}
				</button>
			</div>
		</div>
	);
}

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
	const [signup, setSignup] = useState(false);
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
		setError("");
		if (signup) {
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
			const authenticated = signup
				? await register(username, password)
				: await login(username, password);
			identityCheck.current += 1;
			setSignup(false);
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
			<main className="flex min-h-dvh flex-col items-center justify-center gap-8 bg-[#080808] p-6 text-[13px] leading-4 font-[440] tracking-[-0.04px] text-[#fafafa] scheme-dark">
				<img
					alt=""
					className="h-[50px] w-auto"
					height={639}
					src="/brand/icon_dark.png"
					width={500}
				/>
				<form className="flex w-full max-w-80 flex-col gap-6" onSubmit={submit}>
					<h1
						className="text-center text-[15px] leading-5 font-[530] motion-safe:animate-in motion-safe:fade-in"
						key={signup ? "signup" : "login"}
					>
						{signup ? "Sign up" : "Sign in"} to EvidentRAG
					</h1>
					<label className="flex flex-col gap-2 font-[530]">
						Username
						<input
							aria-describedby={signup ? "username-requirements" : undefined}
							autoComplete="username"
							className={inputClassName}
							name="username"
							placeholder="example"
							required
						/>
					</label>
					<PasswordField key={signup ? "new" : "current"} signup={signup} />
					{signup && (
						<ul className="-mt-2 list-disc space-y-1 pl-5 text-[11px] leading-4 text-[#999] motion-safe:animate-in motion-safe:fade-in">
							<li id="username-requirements">
								Username: 3–32 letters, numbers, periods, underscores, or
								hyphens.
							</li>
							<li id="password-requirements">Password: 12–1024 characters.</li>
						</ul>
					)}
					{error && (
						<p className="wrap-anywhere text-red-300" role="alert">
							{error}
						</p>
					)}
					<button
						className="h-8 rounded-[6px] bg-[#5c5c5c] bg-linear-to-b from-white/20 to-transparent font-[530] text-white shadow-[0_-0.5px_0_rgb(255_255_255/0.3),0_0_0_0.5px_rgb(255_255_255/0.4),0_1px_2px_rgb(0_0_0/0.4)] transition-colors hover:bg-[#696969] disabled:cursor-wait disabled:opacity-60"
						disabled={busy}
						type="submit"
					>
						{signup ? "Create account" : "Sign in"}
					</button>
				</form>
				<p className="text-center leading-none text-[#aeaeae]">
					{signup ? "Already have an account?" : "Don’t have an account yet?"}{" "}
					<button
						className="ml-0.5 font-[530] text-[#fafafa] underline decoration-white/20 underline-offset-2 hover:decoration-current disabled:cursor-wait"
						disabled={busy}
						onClick={() => {
							setError("");
							setSignup(!signup);
						}}
						type="button"
					>
						{signup ? "Sign in" : "Create account"}
					</button>
				</p>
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
