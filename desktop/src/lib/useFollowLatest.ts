import { useCallback, useLayoutEffect, useRef, useState } from 'react';

// Account for fractional scroll offsets at non-integer Windows display scales.
const BOTTOM_TOLERANCE = 2;

export function useFollowLatest(startAtBottom = true) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const following = useRef(startAtBottom);
  const lastTop = useRef(0);
  const [awayFromBottom, setAwayFromBottom] = useState(false);

  const jumpToLatest = useCallback(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    following.current = true;
    viewport.scrollTop = viewport.scrollHeight;
    lastTop.current = viewport.scrollTop;
    setAwayFromBottom(false);
  }, []);

  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    const content = contentRef.current;
    if (!viewport || !content) return;

    const atBottom = () =>
      viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop <= BOTTOM_TOLERANCE;

    const sync = (resized: boolean) => {
      // Compare positions before pinning. A large incoming chunk can move the
      // bottom a long way without the reader having scrolled at all.
      if (viewport.scrollTop < lastTop.current && !atBottom()) following.current = false;
      if (resized && following.current) viewport.scrollTop = viewport.scrollHeight;
      const pinned = atBottom();
      if (pinned) following.current = true;
      lastTop.current = viewport.scrollTop;
      setAwayFromBottom(!pinned);
    };

    const onScroll = () => sync(false);
    const observer = new ResizeObserver(() => sync(true));
    viewport.addEventListener('scroll', onScroll, { passive: true });
    observer.observe(viewport);
    observer.observe(content);
    sync(true);
    return () => {
      viewport.removeEventListener('scroll', onScroll);
      observer.disconnect();
    };
  }, []);

  return { viewportRef, contentRef, awayFromBottom, jumpToLatest };
}
