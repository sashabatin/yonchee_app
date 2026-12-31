// One command or one button tap against the bot in Telegram Web K, and what the
// bot did in answer. The pages go through send_wait_next.js; this is for the rest
// of the interface: /start, /interface, /limits, the buttons under a message.
//
// Before each call say what to do (and, once, which chat is expected):
//   browser_evaluate: () => { window.__botTitle = '<title of the bot chat>';
//                             window.__act = { say: '/interface' }; }
//   or  window.__act = { tap: 'Deutsch' }   a button of the newest message of the
//                                           bot that has buttons; "starts with"
//   or  window.__act = [ {...}, {...} ]     several steps in one call
//   optional fields: wait: 'voice'  wait for a voice message (a cold start can
//                                   take a minute), otherwise the wait ends when
//                                   nothing new came for `quiet` seconds (4);
//                    max: seconds to wait at most (90); len: characters of each
//                    message to return (400).
//
// A tap often makes the bot EDIT the message that held the button (a menu turns
// into its confirmation) and send nothing new: `edited` is the text of that
// message after the wait.
async (page) => {
  const { title, expected, act } = await page.evaluate(() => ({
    title: document.querySelector('.chat.active .peer-title')?.innerText,
    expected: window.__botTitle,
    act: window.__act,
  }));
  if (!expected) return { abort: 'set window.__botTitle to the title of the bot chat first' };
  if (title !== expected) return { abort: 'wrong chat: ' + title };
  // An array is done in order, one result each; the first step that cannot be
  // done ends the run. Fewer calls: the tool prints this whole file every time.
  if (Array.isArray(act)) {
    const all = [];
    for (const step of act) {
      const out = await one(step);
      all.push(out);
      if (out.abort) break;
    }
    return all;
  }
  return one(act);

  async function one(act) {
  if (!act || (!act.say && !act.tap)) return { abort: 'set window.__act to { say } or { tap }' };

  const before = await page.evaluate(() => Math.max(0, ...[...document.querySelectorAll('.chat.active .bubbles .bubble')].map(b => +b.dataset.mid || 0)));
  let tapped = 0, textBefore = '';
  const t0 = Date.now();

  if (act.say) {
    await page.locator('.chat.active .input-message-input[contenteditable="true"]').first().click();
    await page.keyboard.type(act.say, { delay: 20 });
    await page.waitForTimeout(400);
    await page.keyboard.press('Enter');
  } else {
    const found = await page.evaluate((label) => {
      const held = [...document.querySelectorAll('.chat.active .bubbles .bubble[data-mid]')]
        .filter(b => !b.classList.contains('is-out') && b.querySelector('.reply-markup-button'))
        .sort((a, b) => +a.dataset.mid - +b.dataset.mid).pop();
      if (!held) return { error: 'no message with buttons' };
      const labels = [...held.querySelectorAll('.reply-markup-button')].map(x => x.innerText.trim());
      const index = labels.findIndex(x => x.startsWith(label));
      if (index < 0) return { error: 'no such button among: ' + labels.join(' / ') };
      return { mid: +held.dataset.mid, index, text: held.querySelector('.message')?.innerText || '' };
    }, act.tap);
    if (found.error) return { abort: found.error };
    tapped = found.mid;
    textBefore = found.text;
    await page.locator(`.chat.active .bubbles .bubble[data-mid="${tapped}"] .reply-markup-button`).nth(found.index).click();
  }

  const len = act.len || 400;
  const read = () => page.evaluate(({ b, tapped, len }) => {
    const one = (e) => ({
      mid: +e.dataset.mid,
      voice: !!e.querySelector('.audio'),
      dur: (e.querySelector('.audio-time')?.innerText || '').trim(),
      text: (e.querySelector('.message')?.innerText || '').slice(0, len).replace(/\n/g, ' | '),
      buttons: [...e.querySelectorAll('.reply-markup-button')].map(x => x.innerText.trim()),
    });
    const fresh = [...document.querySelectorAll('.chat.active .bubbles .bubble[data-mid]')]
      .filter(e => +e.dataset.mid > b && !e.classList.contains('is-out')).map(one).sort((x, y) => x.mid - y.mid);
    const held = tapped ? document.querySelector(`.chat.active .bubbles .bubble[data-mid="${tapped}"]`) : null;
    return { fresh, held: held ? one(held) : null };
  }, { b: before, tapped, len });

  const quiet = (act.quiet || 4) * 1000, max = (act.max || 90) * 1000;
  let state = { fresh: [], held: null }, seen = '', changedAt = 0, voiceAt = null, firstAt = null;
  while (Date.now() - t0 < max) {
    await page.waitForTimeout(act.wait === 'voice' ? 1000 : 300);
    state = await read();
    const now = JSON.stringify(state);
    if (now !== seen) { seen = now; changedAt = Date.now(); }
    const answered = state.fresh.length > 0 || (state.held && state.held.text !== textBefore.slice(0, len).replace(/\n/g, ' | '));
    if (firstAt === null && answered) firstAt = Math.round((Date.now() - t0) / 100) / 10;
    if (!voiceAt && state.fresh.some(m => m.voice)) voiceAt = Math.round((Date.now() - t0) / 1000);
    if (act.wait === 'voice') {
      if (voiceAt && (Date.now() - t0) / 1000 > voiceAt + 3) break;
    } else if (answered && Date.now() - changedAt >= quiet) {
      break;
    }
  }
  const out = {
    did: act.say || ('tap ' + act.tap),
    // `first`: seconds until the bot's answer was seen (the page is looked at every
    // 0.3 s, once a second while a voice message is awaited). `sec`: until the last change; Telegram Web redraws a message after
    // it arrived (emoji, the time), so `sec` says more than the bot took.
    first: firstAt,
    sec: Math.round((changedAt - t0) / 1000),
    voiceAt,
    edited: state.held ? { text: state.held.text, buttons: state.held.buttons } : undefined,
    bot: state.fresh.map(m => m.voice ? { voice: m.dur } : { text: m.text, buttons: m.buttons.length ? m.buttons : undefined }),
  };
  await page.evaluate((o) => { (window.__results = window.__results || []).push(o); }, out);
  return out;
  }
}
