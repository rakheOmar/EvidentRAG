import { createRoot } from "react-dom/client";
import { StreamingHarness } from "./streaming-harness";

const rootElement = document.querySelector("#root");
if (!(rootElement instanceof HTMLElement))
	throw new Error("Missing benchmark root element");
createRoot(rootElement).render(<StreamingHarness />);
