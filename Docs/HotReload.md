English | [中文](HotReload.zh.md)

# Python Hot Reload

UnrealPython reloads modified Python scripts while the editor, PIE, or a `-game` session started with editor binaries is running. Save a `.py` file and the loaded module that came from it is updated in place: the functions and classes it defines keep their identity and run the new code, so everything that already holds them keeps working. Data takes the values that you changed in the file and keeps its state everywhere else. A change that cannot keep the identity of an existing definition is rejected: the previous version keeps running and UnrealPython asks for a restart.

Hot reload is an editor-build feature. Packaged builds do not watch script files and do not include the `ue_hotreload` module.

## Triggering a reload

- **Automatic**: UnrealPython watches the script directory (`Content/Scripts`, or the `[UnrealPython] ScriptPath` override) and every entry of **Project Settings -> Plugins -> Unreal Python -> Additional Paths**. When `.py` files change, it waits until no file has changed for 0.3 seconds and then reloads the loaded modules of those files on the game thread. A file that was saved without a change is not executed again. When too many files change at once to report them one by one (switching branches, for example), every loaded script is compared with its file instead. Commandlets do not watch.
- **Console command**: `UnrealPython.Reload` compares every loaded script with its file and reloads the ones that changed, whether or not the watcher reported them. `UnrealPython.Reload game.player game.inventory` reloads the named loaded modules, whether or not their files changed.
- **Python**:

  ```python
  import ue_hotreload

  ue_hotreload.reload_modules(["game.player"])
  ue_hotreload.reload_files([r"D:/MyProject/Content/Scripts/game/player.py"])
  ue_hotreload.reload_modified()
  ```

  `reload_modules` and `reload_files` reload what they are given. `reload_modified()` reloads every loaded script whose file differs from the source it was executed from; `reload_modified(paths)` does the same for the given files only, which is what the watcher calls.

  `ue_hotreload.reload_module(module_or_name)`, which `ue.ReloadModule` calls in editor builds, reloads one module and returns it, or raises `ue_hotreload.ReloadError` when the module kept its previous version.

  `reload_modules`, `reload_files`, and `reload_modified` return a `ReloadReport`:

  | Field | Meaning |
  | --- | --- |
  | `reloaded` | Names of the modules that re-executed successfully, in reload order |
  | `failed` | Module name to error for modules that raised and kept their previous version |
  | `rejected` | Module name to the changes that require a restart; these modules kept their previous version |
  | `functions`, `classes` | Functions and classes updated in place |
  | `kept` | Globals that kept their previous values |
  | `instances` | Instances created while the modules re-executed that moved to the classes the reload kept |
  | `rebound` | Always 0; kept for compatibility (a reload no longer replaces definitions) |
  | `references` | References in dictionaries, lists, sets, object attributes, closures, default arguments, and class attributes moved to the objects the reload kept, or reverted because their module kept its previous version |

  `succeeded` is true when no module failed or was rejected.

The editor shows a notification when a reload fails (a syntax error, or an exception while the module re-executes) or is rejected; the Output Log has the details.

Turn off **Auto Reload Scripts** in the same settings section to reload only on demand with `UnrealPython.Reload`.

Only modules that are already imported are reloaded. A new file, or one that has not been imported yet, is picked up by the next regular `import`. Deleting a file does not unload its module, and deleting a definition from a file does not remove it from the module.

A module whose reload failed is tried again when a module that it imports reloads: when `b.py` fails because `a.py` has an error, fixing `a.py` reloads both.

For IDE completion of `ue_hotreload`, add `Plugins/UnrealPython/Content/Python` to the analysis paths next to `Tools/pystubs`.

## What a reload does

A reload updates the module in place:

1. The module body re-executes in the existing module namespace, creating new function and class objects.
2. Every name that existed before gets its previous object back, updated from the reloaded one:

| Previous object | After the reload |
| --- | --- |
| Function | The same object runs the reloaded code, defaults, annotations, and docstring. References held anywhere (`from m import f`, callbacks, bound methods, decorator wrappers, `functools.lru_cache`) see the new code; a `functools.lru_cache` drops its cached results when the code changed. |
| Class | The same class. Its methods, properties, static and class methods are updated in place, new members are added, and nested classes are updated the same way. Instances, subclasses in any module, `isinstance` checks, and `super()` keep working. Abstract methods are recomputed, so removing `@abstractmethod` makes the class instantiable. |
| Enum class | The same class and the same members when the member names and values did not change; methods are updated in place. |
| `ue.uclass`, `ue.ustruct`, `ue.uenum` type | The same Python type and the same Unreal class, struct, or enum when the definition did not change; see [Unreal types](#unreal-types). |
| Any other global | Keeps its value unless the file changed the statement that assigns it; see [Data and state](#data-and-state). |

Editing only a method body therefore leaves every enum, struct, and class in the file, including the edited one, with its original identity.

A function keeps its identity also when its shape changes:

- When the reloaded code uses other closure variables, for example because a method starts calling `super()`, the function object passes its calls on to the reloaded function. Callers, bound methods, and engine callbacks hold the same object as before; `inspect.signature` describes the reloaded function, and a traceback shows one extra frame.
- A member that changes between an instance method, a static method, a class method, and a property is updated: the function behind it stays the same object. A function that gains or loses a wrapper such as `functools.lru_cache` keeps running the reloaded code, and the modules that imported it get what the name holds now.
- A function that a decorator turned into an object, such as a command object that stores the function, keeps that object, and the function behind it runs the reloaded code. Changing the arguments of the decorator replaces the object.
- Functions that the module created before the reload and that are still referred to, such as a nested callback that is still registered, run the reloaded code when it uses the same closure variables and parameters; otherwise they keep the code they were created with.
- A `functools.singledispatch` function keeps the implementations that other modules registered.

A name that now refers to another definition, such as `handler = slow_handler` instead of `handler = fast_handler`, is rebound to it; both definitions keep their identity.

Re-created classes are matched with their previous versions by qualified name among the classes that the module's globals hold, directly or as nested classes. This includes classes made by a factory function and stored in a global (`Actor = make_actor_class()`), and classes that a decorator replaces, such as `@dataclass(slots=True)` classes. A class that no global holds, such as a class that a factory registers in another module's registry, is matched when the module made exactly one class with that qualified name before and makes exactly one now; otherwise the reload is rejected, because the classes cannot be told apart.

Code that runs while the module re-executes may store the new objects elsewhere, for example a class registered by `__init_subclass__` or a decorator, or a class used as a default argument. After the reload, references to those new objects in dictionaries, lists, deques, sets, `__slots__`, object attributes, closures, default arguments, `functools.partial` objects, and class attributes, including references held one level deep in tuples, bound methods, and weak references, are moved to the previous objects, and instances created during the reload move to the previous classes. Classes that the reload adds derive from the classes it kept.

Registrations that the module repeats are not duplicated:

- When a list already holds the previous object, the re-created one does not add a second entry, so `bus.handlers.append(on_event)` at module level leaves one handler after any number of reloads. A registration that the file makes more often than before is added.
- An object that the module creates again for a global or class attribute that keeps its value stands for the kept object. With `manager = Manager()` and an `__init__` that subscribes `self.on_tick`, the subscription of the kept manager stays the only one, and a table that the module hands to another module stays the table that the global keeps. This holds for the objects that the statement itself creates: an instance made by calling a class defined in Python, and a dictionary, list, or set written as a display or comprehension. An object that the statement looks up, such as `level = levels.current()`, is that object and is left alone.

Dictionaries keyed by name and sets do not duplicate entries in the first place. Registrations that the engine holds, such as a delegate binding or a console command, are made again when the module body makes them; undo them in `__before_reload__`.

When several files change together, imported modules reload before the modules that import them. Before a module re-executes, the references to what the modules it imports re-created are settled, so its module-level code sees the classes the reload kept, for example in a registry that `__init_subclass__` filled. A module that does not reload is rolled back before the next module re-executes, so the modules after it build on the state before it.

If a file has a syntax error, the error is reported right away: the module is not touched and its reload hooks do not run. If a module raises while it re-executes, its previous namespace is restored, the error is logged, and the previous version stays active, including the code behind the UFunctions and `_post_init` of its Unreal types. If checking or updating the previous definitions raises, for example because a metaclass refuses an attribute, the updates already made are undone and the module is reported as failed. Fix the file and save it again.

### Modules that keep their previous version

When a module's reload is rejected or fails, what its re-executed code registered elsewhere is reverted. Before each module re-executes, UnrealPython copies the dictionaries (class and object attributes included), lists, sets, and objects with `__slots__` that refer to the module's definitions, or to callbacks that factories of other modules made for its globals, directly or through a tuple, bound method, or weak reference. Containers that hold instances of the module's classes are copied when they are registries: module globals, class attributes, or module namespaces. When the module keeps its previous version:

- An entry of such a container that the re-executed code changed gets back the value it held before the module re-executed, and an entry that it removed, for example a route it unregistered, comes back. Lists get back their order and repetitions, and slots their values or emptiness. Modules reloaded earlier in the same batch keep what they registered, also in containers that were empty before the batch.
- An entry that the re-executed code added, for example a route registered for the first time, under a new name, or by a new class, is removed, also from containers that did not refer to the module before. Entries that a module imported for the first time while the module re-executed registered stay, and so does that module.
- Classes whose class statement raised after they were created (in `__init_subclass__` or in a metaclass, for example after registering themselves) are reverted the same way.
- A kept `ue.uclass`, `ue.ustruct`, or `ue.uenum` type that code later in the module changed, for example an outer class decorator, gets its previous attributes back.
- `ue.uclass`, `ue.ustruct`, and `ue.uenum` types that the reload added are discarded, so saving the file again can add them.

Only the objects that the re-executed code created are reverted: classes that did not exist before, the instances of those classes, functions (lambdas included) that run the code compiled for this reload, and the objects that it created for the module's globals and class attributes. Functions and classes that it merely refers to, such as those of other modules, stay untouched, as do other effects of that code, such as data written to files.

### Changes that require a restart

Some changes cannot keep the identity of an existing definition:

- a class whose base classes, metaclass, `__slots__`, enum members, or named tuple fields changed;
- a function that became a class, or a class that became a function;
- an asynchronous generator function whose closure variables changed;
- a `ue.uclass`, `ue.ustruct`, or `ue.uenum` type whose definition changed, or a class that gained or lost one of these decorators;
- a `ue.uclass`, `ue.ustruct`, or `ue.uenum` type that the reload adds under the name of an existing Unreal type, for example a class moved into another scope, or one made by a factory whose result no module global holds; see [Unreal types](#unreal-types).

UnrealPython checks every definition of the module before it updates anything. When it finds one of these changes, nothing in the module is updated, not even the changes that could be applied on their own: the previous version keeps running, and the module is listed in `ReloadReport.rejected`. The Output Log shows an error naming each change, and the editor shows a notification asking for a restart. Restart the editor or the game session to apply the changes, or revert them to keep working without a restart.

When a module raises while it re-executes because of such a change (for example a class decorated with `ue.uclass` whose base class lost its decorator), the reload is reported as rejected, with the error added to the reasons.

### Unreal types

Types defined with `ue.uclass`, `ue.ustruct`, and `ue.uenum` keep their Python type and their Unreal type while their definition does not change: the Python base classes (mixins included, in order), decorator options, `ue.uproperty` declarations (names compared case-sensitively), `ue.ufunction` declarations (parameters, return types, flags, default values, docstrings, and meta-data), replication settings, and enum values. The order in which a class declares its UFunctions is not part of the definition. UFunctions and `_post_init` then run the reloaded Python code once the whole module re-executed successfully, also when they start calling `super()`, and existing objects, struct values, and enum entries stay valid.

A hot reload never regenerates an Unreal type. When the definition changes, or when a class gains or loses its `ue.uclass`, `ue.ustruct`, or `ue.uenum` decorator, the module's reload is rejected with the reason, for example `the definition of Unreal class 'Enemy' changed: property 'Armor' changed`. Existing objects, struct values, and enum entries keep their type and the previous code; restart to apply the change.

`_post_init` is inherited like any method: a `ue.uclass` or `ue.ustruct` type that does not define it runs the `_post_init` of the nearest base type that defines it in Python. A type that defines its own calls `super()._post_init()` to run the inherited one as well. A type that starts or stops defining `_post_init` changes its definition.

Types created without a class statement, such as `Actor = ue.uclass()(type("Actor", (ue.Object,), {...}))`, follow the same rules. Types that a factory of another module creates while a module re-executes, such as `Actor = helpers.make_actor()`, re-create the generated type with the same name: it is kept when its definition did not change, its UFunctions then run the reloaded code once the module reloaded, and the reload is rejected otherwise.

Unreal types are named after the Python class name, without its scope, and every generated type is also reachable by that short name. A type that the reload adds must therefore not take the name of an existing generated type: a class with the same name in another scope or in another module, a class moved into another scope, or a factory-made class whose previous version the reload cannot find rejects the reload instead of replacing the existing type. Types that a reload added are discarded when the module's reload is rejected or fails, also when the module itself called `ue.FlushGeneratedTypeReinstancing()` before failing.

A class that derives from an Unreal type keeps its identity only when it is declared with `ue.uclass`, `ue.ustruct`, or `ue.uenum`: a module that defines an undeclared subclass of an Unreal type is rejected on every reload.

## Data and state

A global that is not a function, class, or module is data. On a reload it takes the value from the file when you changed the statement that assigns it, and keeps the value it has when you did not:

```python
MAX_HP = 120                              # edited from 100: takes 120
SPAWN_TABLE = {"slime": 3, "bat": 1}      # entry added: takes the new table
RUN_SPEED = WALK_SPEED * 2                # WALK_SPEED was edited: computed again
_timers: dict[int, Timer] = {}            # untouched: keeps the timers it holds
manager = Manager()                       # untouched: stays the same object
```

- A statement counts as changed when its code differs; comments and formatting do not count. A statement that reads a name whose statement changed counts too.
- The statements that fill a global after it is assigned belong to it: changing or adding `TABLE["hp"] = 120`, `ROUTES.append("/b")`, or `settings.volume = 5` at module level makes `TABLE`, `ROUTES`, or `settings` take what the file builds.
- Functions and classes that you add to the file are registered in the dictionaries, lists, and sets of the module that keep their values: a handler table that a decorator of the module fills gets the new handler, and the subclasses that a base class collects get the new subclass. The other entries stay as they are.
- A name that the running program bound to something else keeps it: with `handler = fast_handler` in the file and `module.handler = slow_handler` set at runtime, `handler` stays `slow_handler` until you change that statement.
- The Output Log names the globals that took new values.
- Class attributes follow the same rule: `walk_speed = 450` in a class body applies when you edit it, and a registry that the class holds keeps its entries.
- A name that held a function or class and that the file now assigns data to takes the data.
- Names starting and ending with double underscores, such as `__all__` or `__match_args__`, always take the reloaded values.
- Modules that imported a changed global with `from config import MAX_HP` get the new value too. An import under another name (`import ... as`) and a star import are not followed.
- When a global takes a new object that its statement creates, as in `manager = Manager(debug=True)` or a table display with a new entry, the references to the previous object in other modules' globals, containers, and object attributes move to the new object, and what the two registered is not listed twice. A global that switches from one existing object to another, as in `START = levels.LEVELS[1]`, only changes itself.

What you changed is found by comparing the file with the source that the loaded module was executed from. UnrealPython remembers that source for the scripts under the directories it watches (`ue_hotreload.track_sources`). For a module whose source it does not have, such as one loaded from outside those directories, data keeps its previous values, and the reload logs a warning when the file changes an UPPER_CASE constant.

To take the values from the file on every reload, also when the statement did not change, list the names in `__reload_use_new__`, at module level for globals or in the class body for class attributes. This resets state on purpose:

```python
_spawned: list[Actor] = []

# Start from an empty list after every reload.
__reload_use_new__ = ("_spawned",)


class InventoryScreen(UiViewBase):
    opened_count = 0

    __reload_use_new__ = ("opened_count",)
```

`__reload_use_new__` accepts a single name or a sequence of names, and applies to data only: a listed name that holds a function or class defined by the module keeps its identity and is updated in place, and the reload logs a warning naming it.

Values captured by decorators (closure variables of a decorator's wrapper) take the reloaded values.

When keeping state needs code, define hooks:

```python
def __before_reload__():
    # Runs on the previous version, before the module re-executes.
    # Raising cancels this module's reload.
    unregister_console_commands()
    return {"selection": current_selection()}


def __after_reload__(state):
    # Runs on the reloaded module after the whole reload batch finished.
    register_console_commands()
    restore_selection(state["selection"])
```

`__after_reload__` receives `None` when the module has no `__before_reload__`. If the reload fails after `__before_reload__` ran, the restored previous version's `__after_reload__(state)` still runs, so it can undo the teardown.

## Limitations

- Existing instances keep their `__dict__`. Attributes that a changed `__init__` now creates are missing on objects created before the reload; give them class-level defaults or set them in `__after_reload__`.
- Removing a method, attribute, or global from the file does not remove it from the module or class.
- A dataclass whose fields changed is updated in place, and `dataclasses.fields()` reports the new fields; objects created before the reload lack the new fields.
- A value that a function computed keeps its value when only the body of that function changed: after an edit of `build_table()`, `TABLE = build_table()` keeps the table it has. List `TABLE` in `__reload_use_new__`, or edit its statement.
- An object that a function returns, as in `manager = make_manager()`, is not matched with the one that the global keeps: the function may return an object that exists elsewhere. What such an object registers when it is created is registered again on every reload; undo it in `__before_reload__`, or create the object by calling its class.
- What the `__init__` of a re-created object registers apart from the object itself and its bound methods, such as timers that it creates, is registered again on every reload.
- A function that was created before the reload keeps the default values of its parameters.
- An object that replaces a previous one moves the references to it when the reload batch ends; modules that re-execute later in the same batch still see both.
- References nested deeper than one level (a tuple inside a tuple), and references in frozensets, named tuples, and dictionary keys that are tuples, are not moved to the previous objects.
- A `collections.deque` gets the objects that a reload kept, but is not rolled back when a module keeps its previous version.
- When a module keeps its previous version, an entry that its re-executed code wrote over a value of another module, in a container that did not refer to the module before, is removed rather than restored. A callback that a factory of another module made is rolled back only in containers that referred to the module before.
- A module's module-level code sees the settled classes of the batch's modules that it imports (as found in its source); a module that only reaches another module's registrations by name, without importing it, may still see that module's re-created classes until the batch ends.
- `ue_site.on_init()` is not called again when `ue_site.py` reloads; use `__after_reload__`.
- A reload walks every Python object four times: twice before the modules re-execute, to find the containers that refer to them, and twice afterwards, to move references. Settling a module for the modules that import it walks the objects once more. A reload of one module takes about half a second in a large project; reloading hundreds of modules at once takes about twenty seconds. A file with a syntax error, or one that was saved without a change, costs none of this.

## Relation to `ue.ReloadModule`

In editor builds, `ue.ReloadModule(module)` is a hot reload of that module (`ue_hotreload.reload_module`): it keeps the identity of the module's definitions and returns the module, or raises `ue_hotreload.ReloadError` when the reload was rejected or failed and the previous version keeps running. Builds without the editor still perform a plain `importlib.reload` followed by generated type re-instancing.

## Tests

`Tools/Tests/test_ue_hotreload.py` covers the reload behavior with a stock CPython and a stand-in `ue` module:

```bash
python -m unittest discover -s Plugins/UnrealPython/Tools/Tests -p "test_ue_hotreload.py"
```

`Tools/Tests/run_hotreload_engine_test.py` runs the reloader in the engine: it starts a headless `-game` session with a script directory of its own under the project's `Saved` folder, edits scripts there, and checks what the watcher, the reloader, and the generated Unreal types do:

```bash
python Plugins/UnrealPython/Tools/Tests/run_hotreload_engine_test.py --editor "<UE>/Engine/Binaries/Win64/UnrealEditor-Cmd.exe" --project MyProject.uproject
```
