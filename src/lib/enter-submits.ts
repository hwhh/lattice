/** Whether a keydown is an Enter that should submit. The Enter that confirms IME composition (some browsers report keyCode 229) must not. */
export function entersSubmit(event: { key: string; keyCode: number; nativeEvent: { isComposing: boolean } }): boolean {
  return event.key === "Enter" && !event.nativeEvent.isComposing && event.keyCode !== 229;
}
