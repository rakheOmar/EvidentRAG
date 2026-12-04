import { fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { ThemeProvider, useTheme } from "./theme-provider";

afterEach(() => {
	localStorage.clear();
});

it("toggles and persists the theme once per shortcut in strict mode", () => {
	const setItem = vi.spyOn(Storage.prototype, "setItem");
	function CurrentTheme() {
		const { theme } = useTheme();
		return <span>{theme}</span>;
	}
	render(
		<StrictMode>
			<ThemeProvider defaultTheme="light" disableTransitionOnChange={false}>
				<CurrentTheme />
			</ThemeProvider>
		</StrictMode>,
	);
	fireEvent.keyDown(window, { key: "d" });
	expect(screen.getByText("dark")).toBeInTheDocument();
	expect(localStorage.getItem("theme")).toBe("dark");
	expect(setItem).toHaveBeenCalledTimes(1);
	fireEvent.keyDown(window, { key: "d" });
	expect(screen.getByText("light")).toBeInTheDocument();
	expect(localStorage.getItem("theme")).toBe("light");
	expect(setItem).toHaveBeenCalledTimes(2);
});
