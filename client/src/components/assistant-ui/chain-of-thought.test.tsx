import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it } from "vitest";
import {
	ChainOfThought,
	ChainOfThoughtContent,
	ChainOfThoughtHeader,
	ChainOfThoughtStep,
} from "./chain-of-thought";

beforeEach(() => {
	Element.prototype.getAnimations ??= () => [];
});

afterEach(cleanup);

it("preserves trace content through repeated disclosure toggles", () => {
	render(
		<ChainOfThought>
			<ChainOfThoughtHeader>Process trace</ChainOfThoughtHeader>
			<ChainOfThoughtContent>
				<ChainOfThoughtStep label="Searching documents" />
				<ChainOfThoughtStep label="Reading evidence" />
			</ChainOfThoughtContent>
		</ChainOfThought>,
	);

	const trigger = screen.getByRole("button", { name: "Process trace" });
	expect(trigger.getAttribute("aria-expanded")).toBe("false");

	for (let i = 0; i < 3; i++) {
		fireEvent.click(trigger);
		expect(trigger.getAttribute("aria-expanded")).toBe("true");
		expect(screen.getByText("Searching documents")).toBeTruthy();
		expect(screen.getByText("Reading evidence")).toBeTruthy();
		fireEvent.click(trigger);
		expect(trigger.getAttribute("aria-expanded")).toBe("false");
	}
});
