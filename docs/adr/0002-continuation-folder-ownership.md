# Keep Current Gemini Folder by Default on Continuing Bridge Turns

Automatically applying `default_shared_folder()` whenever `directory` and `shared_folder` were omitted forced every continuation **Bridge Turn** back to the global default folder, silently changing project context on bound **Native Tasks** and adding ~2 seconds of menu switching per turn. We now apply `default_shared_folder()` only when creating a brand-new **Native Task**, defaulting continuing turns (`binding_id` or `continue_from_task_id`) to Gemini's current folder (`"current"`) while persisting explicit per-conversation folder selections.

## Considered Options

- **Apply `default_shared_folder()` on all turns**: Prevents drift from a global default, but breaks project isolation on imported **Native Tasks** and wastes ~2 seconds verifying menus on every continuation turn.
- **Default continuations to `"current"` and persist explicit overrides (chosen)**: Preserves each **Native Task**'s established folder, removes redundant menu round-trips, and still allows per-conversation overrides in ACP configuration.
