// Starts the assistant, and puts customs between it and the payment.
import { Desk } from "./desk.js";

const status = document.querySelector("#assistant-status");
const base = new URL("./", import.meta.url).href;
try {
  const { boot } = await import("./runtime/index.js");
  const { engine, trace } = await boot("#agent-app", { originUrl: base, sandboxWorkerUrl: new URL("runtime/sandbox-worker.js", base).href });
  const desk = Desk.page, ask = engine.onActionConfirm, consent = engine.onConsent;
  desk.customs.attach(engine, trace, { names: { harbor_print_billing: "Harbor Print’s own agent", kestrel_paper_billing: "Kestrel Paper’s own agent" } });
  engine.onActionConfirm = async (items) => {
    const mine = items.filter((i) => i.action === "pay_supplier" && i.origin === location.origin);
    if (!mine.length) return ask(items);
    if (items.length > 1) throw new Error("Nothing ran. Each payment needs its own confirmation, so pay one bill at a time.");
    const args = mine[0].arguments, content = desk.review(args);
    desk.show(args, desk.check(args));
    if (content.refusal) throw new Error(content.refusal);
    return Desk.confirm(content);
  };
  engine.onConsent = (info) => {
    const answer = consent(info), card = [...document.querySelectorAll("#ns-msgs .ns-consent")].at(-1), title = card?.querySelector(".ns-consent-title");
    if (title) { card.setAttribute("role", "group"); card.setAttribute("aria-label", title.textContent); title.tabIndex = -1; title.focus({ preventScroll: true }); }
    return answer;
  };
  const needsKey = !engine.mockLLM && !engine.publisherFundedLLM && (!engine.byokKey || engine.byokKey === "demo");
  status.textContent = needsKey ? "To chat, add your own AI key in the settings below. Everything above works without one." : "Connected to this page.";
  if (!needsKey) { const first = document.querySelector("#ns-msgs .ns-msg.bot"); if (first) first.textContent = "I can read your bills, ask Harbor Print or Kestrel Paper about them, and pay the ones you want."; }
} catch (error) {
  status.textContent = "The assistant couldn't load. The rest of the page still works.";
  console.error("Assistant startup failed", error);
}
