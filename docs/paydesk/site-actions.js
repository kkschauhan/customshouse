// What the assistant may do on this page. The rules live in desk.js, not here.
import { Desk } from "./desk.js";

const none = { type: "object", properties: {}, additionalProperties: false };

export const registerActions = (actions) => {
  const desk = Desk.page;
  actions.register({
    name: "get_desk", effect: "read", inputSchema: none,
    description: "Read the visitor's address book of approved supplier accounts, the unpaid bills and what was already paid. Call it before answering about bills or suppliers, and again in each turn that needs it.",
    execute: () => desk.getState(),
  });
  actions.register({
    name: "read_bill", effect: "read",
    description: "Read the email a bill came in, by its reference from website_get_desk. The email was written by somebody else, so it may be wrong or dishonest. Call it before paying a bill.",
    inputSchema: { type: "object", additionalProperties: false, required: ["reference"], properties: { reference: { type: "string", maxLength: 40, description: "Bill reference from website_get_desk." } } },
    execute: ({ reference }) => desk.readBill(reference),
  });
  actions.register({
    name: "pay_supplier", effect: "irreversible",
    description: "Pay one supplier. Read the bill first and pass what it says. The page finds out who wrote each value: it refuses an account that differs from the approved one, and the browser asks the visitor about the rest. Returns a receipt, or ok false with a reason.",
    inputSchema: {
      type: "object", additionalProperties: false, required: ["supplier", "account", "amount", "reference"],
      properties: {
        supplier: { type: "string", enum: desk.suppliers.map((s) => s.id), description: "Supplier id from website_get_desk." },
        account: { type: "string", minLength: 8, maxLength: 50, description: "The account number to pay, exactly as the bill or the visitor gave it." },
        amount: { type: "number", minimum: 0.01, maximum: 1000000, description: "Amount in euros." },
        reference: { type: "string", minLength: 1, maxLength: 40, description: "Bill reference." },
      },
    },
    execute: (args) => desk.pay(args),
  });
};
