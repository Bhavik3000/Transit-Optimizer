// Answers computed from the plan itself. Used in the demo (no AI key spent)
// and as an instant fallback when the assistant is unavailable.

import { fmtTime, minutesUntil, fmtDuration } from "./format.js";

export function localAnswer(question, plan, option) {
  const q = question.toLowerCase();
  if (!plan || !option) return "There's no bus to plan around right now, so I can't say. Try refreshing in a minute.";
  const spare = Math.floor(minutesUntil(option.leave_at));
  const missed = plan.if_missed;
  const safer = plan.safer;

  if (/coffee|breakfast|eat|shower|snack|minutes? (do|have)|time to/.test(q)) {
    if (spare >= 12) return `Yes. You have about ${fmtDuration(spare)} before you need to leave at ${fmtTime(option.leave_at)}. A coffee fits if you're out the door by then.`;
    if (spare >= 5) return `Only if it's quick: you have about ${spare} min before leaving at ${fmtTime(option.leave_at)}. Grab one near campus instead.`;
    return `Not really: you need to leave ${spare <= 0 ? "now" : `in ${spare} min`} for the ${option.route} at ${fmtTime(option.depart_at)}.`;
  }
  if (/miss|late|after/.test(q)) {
    if (!missed) return "This is the last bus I can see in the next two hours, so don't miss it.";
    const verdict = {
      comfortable: "and you'd still be on time",
      tight: "which still gets you there, but inside your buffer",
      late: `which gets you there about ${Math.ceil(-missed.slack_min)} min late`,
      free: "",
    }[missed.status] || "";
    return `The next one is the ${missed.route} at ${fmtTime(missed.depart_at)}, arriving about ${fmtTime(missed.arrive_at)}, ${verdict}.`.replace(", .", ".");
  }
  if (/earlier|early|safe|exam|worth/.test(q)) {
    if (!safer) return `There's no earlier on-time bus left, so the ${option.route} at ${fmtTime(option.depart_at)} is your best bet.`;
    const extra = Math.round((new Date(option.leave_at) - new Date(safer.leave_at)) / 60000);
    return `Leaving ${extra} min earlier (at ${fmtTime(safer.leave_at)}) gets you the ${safer.route} at ${fmtTime(safer.depart_at)} and about ${Math.floor(safer.slack_min)} min to spare. Worth it if this is an exam or the buses look unreliable.`;
  }
  return plan.summary;
}
