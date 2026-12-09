import { useQueryClient } from "@tanstack/react-query";
import {
	type FormEvent,
	type ReactNode,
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

		window.addEventListener("focus", validateSession);
		return () => window.removeEventListener("focus", validateSession);
	}, [queryClient, user]);

	async function submit(event: FormEvent<HTMLFormElement>) {
		event.preventDefault();
		const data = new FormData(event.currentTarget);
		const username = String(data.get("username") ?? "");
		const password = String(data.get("password") ?? "");
		setBusy(true);
		identityCheck.current += 1;
		setError("");
		try {
			const submitter = (event.nativeEvent as SubmitEvent).submitter;
			const action =
				submitter instanceof HTMLButtonElement ? submitter.value : "login";
			const authenticated =
				action === "register"
					? await register(username, password)
					: await login(username, password);
			identityCheck.current += 1;
			setRestoring(false);
			clearPrivateState();
			setUser(authenticated);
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
		} catch (cause) {
			setError(asAppError(cause).message);
		} finally {
			setBusy(false);
		}
	}

	if (restoring && !user) return <p role="status">Restoring session…</p>;
	if (!user) {
		return (
			<main className="mx-auto flex min-h-screen max-w-sm flex-col justify-center gap-4 p-6">
				<h1 className="text-2xl font-semibold">Sign in to EvidentRAG</h1>
				<form className="flex flex-col gap-3" onSubmit={submit}>
					<label>
						Username
						<input
							autoComplete="username"
							className="w-full rounded border p-2"
							minLength={3}
							maxLength={32}
							name="username"
							required
						/>
					</label>
					<label>
						Password
						<input
							autoComplete="current-password"
							className="w-full rounded border p-2"
							minLength={1}
							name="password"
							required
							type="password"
						/>
					</label>
					<div className="flex gap-2">
						<button
							className="rounded border px-3 py-2"
							disabled={busy}
							name="action"
							type="submit"
							value="login"
						>
							Sign in
						</button>
						<button
							className="rounded border px-3 py-2"
							disabled={busy}
							name="action"
							type="submit"
							value="register"
						>
							Create account
						</button>
					</div>
				</form>
				{error && <p role="alert">{error}</p>}
			</main>
		);
	}

	return (
		<div key={user.username}>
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
								onClick={() => window.dispatchEvent(new Event("focus"))}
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
				style={
					restoring || focusValidationFailed ? { display: "none" } : undefined
				}
			>
				<div className="flex items-center justify-end gap-3 border-b p-2">
					<span>{user.username}</span>
					<button
						className="rounded border px-3 py-1"
						disabled={busy}
						onClick={signOut}
						type="button"
					>
						Sign out
					</button>
				</div>
				{error && <p role="alert">{error}</p>}
				{children}
			</div>
		</div>
	);
}
