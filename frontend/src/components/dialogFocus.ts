import { useEffect, useRef, type KeyboardEvent, type RefObject } from "react";

/**
 * A dialog that Escape closes whatever was focused when it opened: on opening, the focus moves into the dialog
 * (to the dialog itself unless something inside asked for it, such as an autoFocus field), so its key handler
 * hears the key; on closing, the focus goes back to where it was. Spread the result onto the dialog's element.
 */
export function useDialogKeys<T extends HTMLElement>(onClose: () => void): {
  ref: RefObject<T | null>;
  tabIndex: number;
  onKeyDown: (event: KeyboardEvent) => void;
} {
  const ref = useRef<T>(null);
  useEffect(() => {
    const before = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (ref.current && !ref.current.contains(document.activeElement)) ref.current.focus();
    return () => {
      if (before?.isConnected) before.focus();
    };
  }, []);
  return {
    ref,
    tabIndex: -1,
    onKeyDown: (event) => {
      // A list or a field inside that used the key itself (a picker closing its list) has stopped it already.
      if (event.key === "Escape" && !event.nativeEvent.isComposing) {
        event.stopPropagation();
        onClose();
      }
    },
  };
}
