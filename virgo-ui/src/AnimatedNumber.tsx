import { useEffect, useRef, useState } from 'react';

const duration = 500;
const reducedMotion = '(prefers-reduced-motion: reduce)';

export default function AnimatedNumber({ value, format }: { value: number; format: (value: number) => string }) {
  const [display, setDisplay] = useState(() => window.matchMedia(reducedMotion).matches ? value : 0);
  const current = useRef(display);

  useEffect(() => {
    const preference = window.matchMedia(reducedMotion);
    const initial = current.current;
    let frame = 0;
    let start: number | undefined;

    function show(amount: number) {
      current.current = amount;
      setDisplay(amount);
    }
    function tick(now: number) {
      start ??= now;
      const progress = Math.min(1, (now - start) / duration);
      show(progress === 1 ? value : initial + (value - initial) * (1 - (1 - progress) ** 3));
      if (progress < 1) frame = requestAnimationFrame(tick);
    }
    function finish() {
      if (!preference.matches) return;
      cancelAnimationFrame(frame);
      show(value);
    }

    if (preference.matches) finish();
    else if (initial !== value) frame = requestAnimationFrame(tick);
    preference.addEventListener('change', finish);
    return () => {
      cancelAnimationFrame(frame);
      preference.removeEventListener('change', finish);
    };
  }, [value]);

  return <><span className="sr-only">{format(value)}</span><span aria-hidden="true">{format(display)}</span></>;
}
