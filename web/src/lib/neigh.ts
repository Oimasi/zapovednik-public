// «И-го-го» при нажатии на кнопки: звук синтезируется в браузере (Web Audio), без аудиофайлов.
// Любая ошибка звука молча игнорируется — интерфейс от него не зависит.

let ctx: AudioContext | null = null;
let last = 0;

// Ржание жеребца: Lemasson A. et al., PLOS ONE 2015, doi:10.1371/journal.pone.0118468 (S3 Sound), CC BY 4.0;
// Wikimedia Commons; обрезана тишина, выровнена громкость, перекодировано в MP3.
const SOUND = `${import.meta.env.BASE_URL}sounds/neigh.mp3`;
let audio: HTMLAudioElement | null = null;

export function neigh(): void {
  const now = performance.now();
  if (now - last < 600) return; // не чаще раза в 0,6 с
  last = now;
  try {
    audio ??= new Audio(SOUND);
    audio.volume = 0.6;
    audio.currentTime = 0;
    void audio.play().catch(synth);
  } catch {
    synth();
  }
}

/** Запасной синтезированный звук, если файл недоступен. */
function synth(): void {
  try {
    const Ctor = window.AudioContext ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!Ctor) return;
    ctx ??= new Ctor();
    if (ctx.state === "suspended") void ctx.resume();
    const t = ctx.currentTime;
    const dur = 0.9;
    const osc = ctx.createOscillator();
    osc.type = "sawtooth";
    // высокий визг вниз: «и-го-го» как дрожащий спад тона
    osc.frequency.setValueAtTime(950, t);
    osc.frequency.linearRampToValueAtTime(1150, t + 0.12);
    osc.frequency.exponentialRampToValueAtTime(420, t + dur);
    const lfo = ctx.createOscillator();
    lfo.frequency.setValueAtTime(17, t);
    const depth = ctx.createGain();
    depth.gain.setValueAtTime(90, t);
    lfo.connect(depth).connect(osc.frequency);
    const filter = ctx.createBiquadFilter();
    filter.type = "bandpass";
    filter.frequency.setValueAtTime(1400, t);
    filter.Q.setValueAtTime(0.6, t);
    const gain = ctx.createGain();
    gain.gain.setValueAtTime(0.0001, t);
    gain.gain.exponentialRampToValueAtTime(0.7, t + 0.05);
    gain.gain.setValueAtTime(0.7, t + dur * 0.55);
    gain.gain.exponentialRampToValueAtTime(0.0001, t + dur);
    osc.connect(filter).connect(gain).connect(ctx.destination);
    osc.start(t);
    lfo.start(t);
    osc.stop(t + dur + 0.05);
    lfo.stop(t + dur + 0.05);
  } catch {
    /* звук необязателен */
  }
}

/** Звук на любые кнопки страницы (делегирование, без правок компонентов). */
export function installNeigh(): void {
  document.addEventListener("click", (event) => {
    const target = event.target;
    if (target instanceof Element && target.closest("button, .btn, [role=button]")) neigh();
  }, { capture: true, passive: true });
}
