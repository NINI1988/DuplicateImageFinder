import hashlib

from nicegui import ui, app, context
from PIL import Image
import imagehash
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import os
import json
import ctypes
import uuid
import shutil
import urllib.parse
from datetime import datetime
from collections import defaultdict, deque
from fastapi.responses import FileResponse

CACHE_FILE = "img_cache.json"

# ---------------- CACHE ----------------

def load_cache():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_cache(cache_data):
    try:
        with open(CACHE_FILE, "w") as f:
            json.dump(cache_data, f)
    except Exception as e:
        print(f"Error saving cache: {e}")


cache = load_cache()

# ---------------- LOCAL FILE SERVER FOR IMAGES ----------------

@app.get('/local_file')
def serve_local_file(path: str):
    """
    Exposes a local file via FastAPI route.
    Sets Cache-Control headers to ensure the browser caches the local thumbnails,
    preventing flashing/reloading when cards are refreshed.
    """
    decoded_path = urllib.parse.unquote(path)
    if os.path.exists(decoded_path):
        return FileResponse(
            decoded_path, 
            headers={"Cache-Control": "public, max-age=31536000"}
        )
    return "File not found", 404


def get_image_url(path: Path) -> str:
    return f"/local_file?path={urllib.parse.quote(str(path))}"

# ---------------- TKINTER FOLDER DIALOG ----------------

def pick_folder_tkinter():
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        folder = filedialog.askdirectory(parent=root, title="Select Folder to Scan")
        root.destroy()
        return folder if folder else None
    except Exception as e:
        print(f"Error picking folder with Tkinter: {e}")
        return None

# ---------------- PROCESSING UTILITIES ----------------

def get_file_md5(path: Path) -> str:
    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def compute_hash_and_dims(path: Path):
    with Image.open(path) as img:
        phash = str(imagehash.phash(img))
        w, h = img.size
        return phash, w, h


def process_file(path: Path):
    try:
        mtime = path.stat().st_mtime
        key = str(path)

        # Retrieve cached info if match
        if key in cache and cache[key].get("mtime") == mtime:
            rec = cache[key]
            md5 = rec.get("md5")
            phash = rec.get("hash")
            w = rec.get("width")
            h = rec.get("height")
            
            # Fill missing attributes if older cache format
            updated = False
            if not md5:
                md5 = get_file_md5(path)
                rec["md5"] = md5
                updated = True
            if w is None or h is None:
                with Image.open(path) as img:
                    w, h = img.size
                rec["width"] = w
                rec["height"] = h
                updated = True
                
            if updated:
                cache[key] = rec
                
            return path, md5, phash, w, h

        # Otherwise calculate from scratch
        md5 = get_file_md5(path)
        phash, w, h = compute_hash_and_dims(path)
        cache[key] = {
            "mtime": mtime,
            "md5": md5,
            "hash": phash,
            "width": w,
            "height": h
        }
        return path, md5, phash, w, h

    except Exception:
        return path, None, None, None, None


def format_size(size_bytes):
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"

# ---------------- BK-TREE INDEXED DUPLICATE GROUPING ----------------

def group_duplicates(items, threshold=0):
    """
    Groups duplicates using Multi-Index Hash Bucketing.
    Time Complexity: O(N log N) grouping instead of O(N^2) sequential search.
    
    threshold:
    0	    Nur exakt gleicher pHash (praktisch identische Bilder)
    1-2	    Sehr kleine Unterschiede (z. B. minimale Kompression oder Metadatenänderungen)
    3-5	    Konservative Erkennung ähnlicher Bilder, wenige Fehlertreffer
    6-8	    Guter Standard für die meisten Fotos; erkennt auch leichte Skalierung, Zuschnitt oder Farbänderungen
    9-12	Aggressiver; mehr ähnliche Motive werden gruppiert, aber auch mehr False Positives
    >12	    Meist zu hoch; häufig werden unterschiedliche Bilder fälschlich zusammengefasst
    
    """
    hash_to_files = defaultdict(list)
    for path, md5, phash, w, h in items:
        if not phash:
            continue
        hash_to_files[phash].append((path, md5, w, h))
        
    unique_hashes = list(hash_to_files.keys())
    
    # Divide 64-bit hash into 8 chunks of 8 bits
    # Since Hamming threshold <= 6 (which is < 8), Pigeonhole Principle ensures
    # near-duplicates must share at least one identical 8-bit chunk.
    buckets = [defaultdict(list) for _ in range(8)]
    for phash in unique_hashes:
        try:
            h_int = int(phash, 16)
        except ValueError:
            continue
        for i in range(8):
            chunk = (h_int >> (i * 8)) & 0xFF
            buckets[i][chunk].append(h_int)
            
    visited_hashes = set()
    groups = []
    
    for phash in unique_hashes:
        try:
            h_int = int(phash, 16)
        except ValueError:
            continue
            
        if h_int in visited_hashes:
            continue
            
        component_ints = []
        queue = deque([h_int])
        visited_hashes.add(h_int)
        
        while queue:
            curr = queue.popleft()
            component_ints.append(curr)
            
            candidates = set()
            for i in range(8):
                chunk = (curr >> (i * 8)) & 0xFF
                for cand in buckets[i][chunk]:
                    if cand not in visited_hashes:
                        candidates.add(cand)
                        
            for cand in candidates:
                dist = bin(curr ^ cand).count('1')
                if dist <= threshold:
                    visited_hashes.add(cand)
                    queue.append(cand)
                    
        # Gather all duplicate files belonging to this component
        component_files = []
        for comp_h_int in component_ints:
            comp_h_str = f"{comp_h_int:016x}"
            for path, md5, w, h in hash_to_files[comp_h_str]:
                component_files.append({
                    "path": str(path),
                    "md5": md5,
                    "hash": comp_h_str,
                    "width": w,
                    "height": h,
                    "size": path.stat().st_size if path.exists() else 0
                })
                
        if len(component_files) > 1:
            # Sort files descending by size so the largest file is first (Keep largest candidate)
            component_files.sort(key=lambda x: x["size"], reverse=True)
            groups.append({
                "hash": f"{h_int:016x}",
                "files": component_files
            })
            
    return groups

# ---------------- STATE MANAGEMENT ----------------

state = {
    "folders": [],          # List of selected folder path strings
    "groups": [],           # List of groups: [{"hash": str, "files": [dict, ...]}]
    "scan_results": [],     # Store processed files: [(path, md5, phash, w, h)]
    "selected_files": set(),# Set of path strings to delete
    "preview_file": None,   # Path string of file in preview panel
    "last_deleted": [],     # List of tuples: (original_path_obj, trash_path_obj)
    "cancel": False,
    "search_query": "",
    "min_size_kb": 0,
    "thumbnail_size": "Large", # Options: "Large", "Medium", "Small", "Text Only"
    "expansions": [],       # Keeps reference to ui.expansion objects for expand/collapse actions
    "checkbox_elements": {}, # Maps path_str -> checkbox element in the grid
    "card_elements": {},     # Maps path_str -> card element in the grid
    "updating_checkboxes_programmatically": False
}

# ---------------- ACTIONS ----------------

async def add_folder():
    loop = asyncio.get_running_loop()
    folder = await loop.run_in_executor(None, pick_folder_tkinter)
    if folder:
        if folder not in state["folders"]:
            state["folders"].append(folder)
            render_folders_list()
            
            # Reset scan results on folders change
            state["groups"] = []
            state["scan_results"] = []
            state["selected_files"].clear()
            state["preview_file"] = None
            state["last_deleted"] = []
            render()


def remove_folder(folder_str):
    if folder_str in state["folders"]:
        cleanup_folder_trash(folder_str)
        state["folders"].remove(folder_str)
        render_folders_list()
        
        # Reset scan results on folders change
        state["groups"] = []
        state["scan_results"] = []
        state["selected_files"].clear()
        state["preview_file"] = None
        state["last_deleted"] = []
        render()


def clear_folders():
    empty_trash_to_system()
    state["folders"] = []
    render_folders_list()
    
    state["groups"] = []
    state["scan_results"] = []
    state["selected_files"].clear()
    state["preview_file"] = None
    state["last_deleted"] = []
    render()


def cancel_scan():
    state["cancel"] = True


async def scan(progress_bar, status_lbl, current_slot):
    state["cancel"] = False
    state["selected_files"].clear()
    state["preview_file"] = None
    state["last_deleted"] = []
    
    if not state["folders"]:
        status_lbl.text = "No folders selected"
        with current_slot:
            ui.notify("Please add at least one folder to scan", type="warning")
        return

    status_lbl.text = "Searching folders for image files..."
    
    loop = asyncio.get_running_loop()
    def find_files():
        all_files = []
        for folder_str in state["folders"]:
            folder = Path(folder_str)
            if folder.exists():
                all_files.extend([
                    p for p in folder.rglob("*") 
                    if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
                ])
        return all_files
        
    files = await loop.run_in_executor(None, find_files)
    total = len(files)

    if total == 0:
        status_lbl.text = "No supported images (.jpg, .jpeg, .png, .webp) found."
        progress_bar.value = 0
        with current_slot:
            ui.notify("No images found in the selected folders", type="warning")
        return

    status_lbl.text = f"Scanning {total} files..."
    results = []

    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(process_file, f): f for f in files}

        for i, fut in enumerate(as_completed(futures)):
            if state["cancel"]:
                status_lbl.text = "Scan cancelled."
                progress_bar.value = 0
                with current_slot:
                    ui.notify("Scan cancelled by user", type="info")
                return

            res = fut.result()
            path, md5, phash, w, h = res
            if phash:
                results.append(res)
                
            progress_bar.value = (i + 1) / total
            status_lbl.text = f"Scanned {i+1}/{total} — ...\\{path.parent.name}\\{path.name}"
            await asyncio.sleep(0.001)

    save_cache(cache)

    status_lbl.text = "Grouping duplicates..."
    state["scan_results"] = results
    state["groups"] = await loop.run_in_executor(None, lambda: group_duplicates(results))

    status_lbl.text = f"Scan completed. Found {len(state['groups'])} duplicate groups."
    with current_slot:
        ui.notify(f"Scan complete: Found {len(state['groups'])} duplicate groups!", type="positive")
        render()


def keep_largest():
    state["selected_files"].clear()
    for g in get_filtered_groups():
        # Keep the first file (index 0 is pre-sorted as largest)
        # Select all subsequent files for deletion
        for f in g["files"][1:]:
            state["selected_files"].add(f["path"])
            
    # Update checkboxes and card styles directly in DOM to avoid image reload
    state["updating_checkboxes_programmatically"] = True
    try:
        for path_str, cb in state["checkbox_elements"].items():
            checked = path_str in state["selected_files"]
            cb.value = checked
            
            # Update visual card borders
            if path_str in state["card_elements"]:
                card = state["card_elements"][path_str]
                if path_str == state["preview_file"]:
                    card.classes(remove='normal-preview-card deleted-preview-card', add='active-preview-card')
                elif checked:
                    card.classes(remove='normal-preview-card active-preview-card', add='deleted-preview-card')
                else:
                    card.classes(remove='deleted-preview-card active-preview-card', add='normal-preview-card')
    finally:
        state["updating_checkboxes_programmatically"] = False
        
    render_summary_stats()
    render_preview_panel()


def get_trash_dir_for_file(path: Path) -> Path:
    """Finds which scanning root folder contains this file, and puts it in its trash bin."""
    for folder_str in state["folders"]:
        folder = Path(folder_str)
        try:
            path.relative_to(folder)
            return folder / ".duplicates_trash"
        except ValueError:
            continue
    return path.parent / ".duplicates_trash"


def delete_selected():
    if not state["selected_files"]:
        ui.notify("No files selected for deletion", type="warning")
        return
        
    deleted_this_run = []
    
    for path_str in list(state["selected_files"]):
        p = Path(path_str)
        if p.exists():
            try:
                trash_dir = get_trash_dir_for_file(p)
                trash_dir.mkdir(parents=True, exist_ok=True)
                
                # Add unique identifier prefix to avoid name collisions in trash folder
                unique_name = f"{uuid.uuid4().hex}_{p.name}"
                trash_path = trash_dir / unique_name
                
                shutil.move(str(p), str(trash_path))
                deleted_this_run.append((p, trash_path))
            except Exception as e:
                ui.notify(f"Error moving {p.name}: {e}", type="negative")
                
    if deleted_this_run:
        state["last_deleted"] = deleted_this_run
        state["selected_files"].clear()
        ui.notify(f"Moved {len(deleted_this_run)} files to session trash. Undo is available.", type="positive")
        
        # Filter out deleted files from state["groups"] to update UI instantly without full scan
        deleted_paths = {str(d[0]) for d in deleted_this_run}
        remaining_groups = []
        for g in state["groups"]:
            rf = [f for f in g["files"] if f["path"] not in deleted_paths]
            if len(rf) > 1:
                g["files"] = rf
                remaining_groups.append(g)
        state["groups"] = remaining_groups
        
        if state["preview_file"] in deleted_paths:
            state["preview_file"] = None
            
        render()


def undo_delete():
    if not state.get("last_deleted"):
        ui.notify("Nothing to undo", type="warning")
        return
        
    restored_count = 0
    for original_path, trash_path in state["last_deleted"]:
        try:
            op = Path(original_path)
            tp = Path(trash_path)
            if tp.exists():
                op.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(tp), str(op))
                restored_count += 1
        except Exception as e:
            ui.notify(f"Error restoring {Path(original_path).name}: {e}", type="negative")
            
    if restored_count > 0:
        ui.notify(f"Restored {restored_count} files successfully!", type="positive")
        regroup()
        state["last_deleted"] = []
        render()


def regroup():
    existing_results = [r for r in state["scan_results"] if Path(r[0]).exists()]
    state["groups"] = group_duplicates(existing_results)


def cleanup_folder_trash(folder_str):
    """Sends folder's .duplicates_trash to Recycle Bin."""
    trash_dir = Path(folder_str) / ".duplicates_trash"
    if trash_dir.exists():
        import send2trash
        try:
            send2trash.send2trash(str(trash_dir))
        except Exception as e:
            print(f"Error sending trash from {folder_str} to system bin: {e}")


def empty_trash_to_system():
    for folder_str in state["folders"]:
        cleanup_folder_trash(folder_str)


def expand_all():
    for exp in state["expansions"]:
        exp.value = True


def collapse_all():
    for exp in state["expansions"]:
        exp.value = False

# ---------------- FILTER LOGIC ----------------

def get_filtered_groups():
    query = state["search_query"].lower().strip()
    min_size_bytes = state["min_size_kb"] * 1024
    
    filtered = []
    for g in state["groups"]:
        matching_files = []
        for f in g["files"]:
            p = Path(f["path"])
            if query and query not in p.name.lower() and query not in str(p).lower():
                continue
                
            if f["size"] < min_size_bytes:
                continue
                
            matching_files.append(f)
            
        if len(matching_files) > 1:
            filtered.append({
                "hash": g["hash"],
                "files": matching_files
            })
            
    return filtered


def update_search(val):
    state["search_query"] = val
    render_groups_list()
    render_summary_stats()


def update_min_size(val):
    state["min_size_kb"] = val
    size_label.text = f"Min: {format_size(val * 1024)}" if val > 0 else "All sizes"
    render_groups_list()
    render_summary_stats()


def update_thumbnail_size(val):
    state["thumbnail_size"] = val
    render_groups_list()

# ---------------- REACTIVE UI FUNCTIONS ----------------

def toggle_select_from_grid(path_str, checked):
    if state.get("updating_checkboxes_programmatically"):
        return
        
    if checked:
        state["selected_files"].add(path_str)
    else:
        state["selected_files"].discard(path_str)
        
    # Update card highlights in-place in browser DOM
    if path_str in state["card_elements"]:
        card = state["card_elements"][path_str]
        if path_str == state["preview_file"]:
            card.classes(remove='normal-preview-card deleted-preview-card', add='active-preview-card')
        elif checked:
            card.classes(remove='normal-preview-card active-preview-card', add='deleted-preview-card')
        else:
            card.classes(remove='deleted-preview-card active-preview-card', add='normal-preview-card')
            
    render_summary_stats()
    render_preview_panel()


def toggle_preview_selection(path_str):
    if path_str in state["selected_files"]:
        state["selected_files"].discard(path_str)
    else:
        state["selected_files"].add(path_str)
        
    # Sync the checkbox in the grid directly without reloading images
    state["updating_checkboxes_programmatically"] = True
    try:
        if path_str in state["checkbox_elements"]:
            state["checkbox_elements"][path_str].value = path_str in state["selected_files"]
            
        if path_str in state["card_elements"]:
            card = state["card_elements"][path_str]
            if path_str == state["preview_file"]:
                card.classes(remove='normal-preview-card deleted-preview-card', add='active-preview-card')
    finally:
        state["updating_checkboxes_programmatically"] = False
        
    render_preview_panel()
    render_summary_stats()


def select_preview_file(path_str):
    old_preview = state["preview_file"]
    if old_preview == path_str:
        return
    state["preview_file"] = path_str
    
    # Update class of the previously active card
    if old_preview and old_preview in state["card_elements"]:
        card = state["card_elements"][old_preview]
        card.classes(remove='active-preview-card')
        if old_preview in state["selected_files"]:
            card.classes(add='deleted-preview-card')
        else:
            card.classes(add='normal-preview-card')
            
    # Update class of the newly active card
    if path_str in state["card_elements"]:
        card = state["card_elements"][path_str]
        card.classes(remove='normal-preview-card deleted-preview-card', add='active-preview-card')
        
    render_preview_panel()


def open_file_natively(path: Path):
    try:
        # Use Windows ShellExecuteW to open file and bring window to foreground
        ctypes.windll.shell32.ShellExecuteW(None, "open", str(path), None, None, 1)
        ui.notify(f"Opened file in default viewer: {path.name}", type="info")
    except Exception as e:
        ui.notify(f"Could not open file: {e}", type="negative")


def open_folder_natively(path: Path):
    try:
        # Use Windows ShellExecuteW to open explorer with selection and bring to foreground
        ctypes.windll.shell32.ShellExecuteW(None, "open", "explorer.exe", f'/select,"{path}"', None, 1)
        ui.notify(f"Opened directory highlighting: {path.name}", type="info")
    except Exception as e:
        ui.notify(f"Could not open folder: {e}", type="negative")


def render_summary_stats():
    stats_container.clear()
    
    groups = state.get("groups", [])
    total_groups_count = len(groups)
    total_duplicates_count = sum(len(g["files"]) for g in groups)
    
    # Calculate potential saving (sizes of all duplicates except the largest in each group)
    total_wasted_size = sum(sum(f["size"] for f in g["files"][1:]) for g in groups)
    
    # Calculate selected count and size
    selected_count = len(state["selected_files"])
    selected_size = 0
    for g in groups:
        for f in g["files"]:
            if f["path"] in state["selected_files"]:
                selected_size += f["size"]

    with stats_container:
        # Card 1: Duplicate Groups Found
        with ui.card().classes('flex-1 bg-slate-800/80 border border-slate-700/50 p-4 rounded-xl shadow-sm'):
            with ui.row().classes('items-center gap-2'):
                ui.icon('photo_library', color='primary').classes('text-xl')
                ui.label("DUPLICATE GROUPS").classes("text-[10px] font-bold text-slate-400 tracking-wider")
            ui.label(f"{total_groups_count} groups ({total_duplicates_count} files)").classes("text-base font-bold text-slate-100")
            
        # Card 2: Potential Saving
        with ui.card().classes('flex-1 bg-slate-800/80 border border-slate-700/50 p-4 rounded-xl shadow-sm'):
            with ui.row().classes('items-center gap-2'):
                ui.icon('storage', color='success').classes('text-xl')
                ui.label("POTENTIAL SAVINGS").classes("text-[10px] font-bold text-slate-400 tracking-wider")
            ui.label(format_size(total_wasted_size)).classes("text-base font-bold text-emerald-400")
            
        # Card 3: Selected for Deletion
        with ui.card().classes('flex-1 bg-slate-800/80 border border-slate-700/50 p-4 rounded-xl shadow-sm'):
            with ui.row().classes('items-center gap-2'):
                ui.icon('delete_sweep', color='warning').classes('text-xl')
                ui.label("MARKED FOR DELETION").classes("text-[10px] font-bold text-slate-400 tracking-wider")
            ui.label(f"{selected_count} files ({format_size(selected_size)})").classes("text-base font-bold text-indigo-400")


def render_groups_list():
    groups_container.clear()
    
    filtered = get_filtered_groups()
    state["expansions"] = []
    state["checkbox_elements"] = {}
    state["card_elements"] = {}
    
    if not filtered:
        with groups_container:
            with ui.column().classes('w-full items-center justify-center py-20 text-center'):
                ui.icon('check_circle', size='4rem').classes('text-emerald-500 mb-2')
                ui.label("No duplicate groups to show").classes('text-lg font-bold text-slate-300')
                ui.label("Add folders and click scan or change filter criteria.").classes('text-sm text-slate-400')
        return

    size_mode = state.get("thumbnail_size", "Large")
    
    # Configure sizes based on dropdown selection
    if size_mode == "Large":
        grid_cols = 'repeat(auto-fill, minmax(180px, 1fr))'
        img_height = 'h-28'
        card_p = 'p-2'
    elif size_mode == "Medium":
        grid_cols = 'repeat(auto-fill, minmax(140px, 1fr))'
        img_height = 'h-20'
        card_p = 'p-1.5'
    elif size_mode == "Small":
        grid_cols = 'repeat(auto-fill, minmax(110px, 1fr))'
        img_height = 'h-14'
        card_p = 'p-1'
    else:  # Text Only
        grid_cols = '1fr'
        img_height = None
        card_p = 'p-2'

    with groups_container:
        for i, g in enumerate(filtered):
            largest_file = g["files"][0]
            wasted_bytes = sum(f["size"] for f in g["files"][1:])
            
            group_title = f"Group {i+1} — {len(g['files'])} duplicates (Wasted: {format_size(wasted_bytes)})"
            
            exp = ui.expansion(group_title, icon='image', value=True).classes(
                'w-full border border-slate-700/50 bg-slate-800/40 rounded-xl overflow-hidden shadow-sm text-white font-semibold'
            )
            state["expansions"].append(exp)
            
            with exp:
                with ui.grid(columns=grid_cols).classes('w-full gap-4 p-4 bg-slate-900/30'):
                    for idx, f in enumerate(g["files"]):
                        path = Path(f["path"])
                        is_largest = (idx == 0)
                        is_previewed = (f["path"] == state["preview_file"])
                        
                        card_class = f'relative flex {card_p} bg-slate-800/80 border rounded-xl overflow-hidden transition-all duration-200 hover:shadow-md hover:border-indigo-500/50 cursor-pointer '
                        
                        if size_mode == "Text Only":
                            card_class += 'flex-row items-center gap-3 w-full justify-between '
                        else:
                            card_class += 'flex-col '
                            
                        if is_previewed:
                            card_class += 'active-preview-card '
                        elif f["path"] in state["selected_files"]:
                            card_class += 'deleted-preview-card '
                        else:
                            card_class += 'normal-preview-card '
                            
                        card = ui.card().classes(card_class)
                        state["card_elements"][f["path"]] = card
                        
                        # Whole card click triggers preview selection
                        card.on('click', lambda _, p=f["path"]: select_preview_file(p))
                        
                        with card:
                            if size_mode == "Text Only":
                                with ui.row().classes('items-center gap-2'):
                                    cb = ui.checkbox(
                                        value=(f["path"] in state["selected_files"]), 
                                        on_change=lambda e, p=f["path"]: toggle_select_from_grid(p, e.value)
                                    ).classes('scale-110')
                                    cb.on('click.stop', lambda: None) # Prevent bubbling click trigger to card
                                    state["checkbox_elements"][f["path"]] = cb
                                    
                                    if is_largest:
                                        ui.label("Keep").classes('text-[9px] font-extrabold px-1 py-0.5 rounded bg-emerald-500/90 text-emerald-950')
                                        
                                    ui.label(path.name).classes('text-xs font-semibold text-slate-200 truncate max-w-xs')
                                
                                with ui.row().classes('items-center gap-4 text-xs'):
                                    ui.label(format_size(f["size"])).classes('text-slate-400')
                                    if f["width"] and f["height"]:
                                        ui.label(f"{f['width']} x {f['height']}").classes('text-slate-500')
                                    
                            else:
                                with ui.row().classes('absolute top-2 left-2 z-10 w-[calc(100%-16px)] justify-between items-center'):
                                    cb = ui.checkbox(
                                        value=(f["path"] in state["selected_files"]), 
                                        on_change=lambda e, p=f["path"]: toggle_select_from_grid(p, e.value)
                                    ).classes('bg-slate-950/80 rounded px-1 scale-110')
                                    cb.on('click.stop', lambda: None) # Prevent bubbling click trigger to card
                                    state["checkbox_elements"][f["path"]] = cb
                                    
                                    if is_largest:
                                        ui.label("Keep").classes('text-[10px] font-extrabold px-2 py-0.5 rounded bg-emerald-500/90 text-emerald-950 shadow-sm')
                                        
                                img_url = get_image_url(path)
                                ui.image(img_url).classes(
                                    f'w-full {img_height} object-cover rounded-lg bg-slate-950'
                                )
                                
                                with ui.column().classes('w-full mt-2 gap-0.5'):
                                    ui.label(path.name).classes('text-xs font-semibold text-slate-200 truncate')
                                    ui.label(format_size(f["size"])).classes('text-[11px] text-slate-400')
                                    if f["width"] and f["height"]:
                                        ui.label(f"{f['width']} x {f['height']}").classes('text-[10px] text-slate-500')


def render_preview_panel():
    preview_container.clear()
    
    path_str = state.get("preview_file")
    if not path_str:
        with preview_container:
            with ui.column().classes('w-full h-full flex items-center justify-center text-center p-6 my-auto'):
                ui.icon('image', size='4rem').classes('text-slate-600 mb-2')
                ui.label("Select an image to preview details").classes('text-slate-400 text-sm')
        return

    path = Path(path_str)
    if not path.exists():
        with preview_container:
            with ui.column().classes('w-full h-full flex items-center justify-center text-center p-6 my-auto'):
                ui.icon('broken_image', size='4rem').classes('text-red-500 mb-2')
                ui.label("File no longer exists").classes('text-slate-400 text-sm')
        return

    size = path.stat().st_size
    mtime = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    
    width, height = "Unknown", "Unknown"
    for r in state.get("scan_results", []):
        if str(r[0]) == path_str:
            width, height = r[3] or "Unknown", r[4] or "Unknown"
            break
            
    is_selected = path_str in state["selected_files"]

    with preview_container:
        with ui.column().classes('w-full h-full justify-between gap-4'):
            with ui.column().classes('w-full gap-4'):
                ui.image(get_image_url(path)).classes('w-full h-60 object-contain rounded-xl bg-slate-950 border border-slate-700/50')
                
                with ui.column().classes('w-full gap-2 text-xs bg-slate-900/50 p-4 rounded-xl border border-slate-800'):
                    with ui.row().classes('w-full justify-between items-start no-wrap'):
                        ui.label("Name:").classes('text-slate-400 font-medium shrink-0 w-16')
                        ui.label(path.name).classes('text-slate-200 font-semibold break-all')
                        
                    with ui.row().classes('w-full justify-between items-start no-wrap'):
                        ui.label("Path:").classes('text-slate-400 font-medium shrink-0 w-16')
                        ui.label(path_str).classes('text-slate-300 break-all text-[10px]')
                        
                    with ui.row().classes('w-full justify-between items-center'):
                        ui.label("File Size:").classes('text-slate-400 font-medium')
                        ui.label(format_size(size)).classes('text-slate-200 font-semibold')
                        
                    with ui.row().classes('w-full justify-between items-center'):
                        ui.label("Resolution:").classes('text-slate-400 font-medium')
                        ui.label(f"{width} x {height}" if width != "Unknown" else "Unknown").classes('text-slate-200 font-semibold')
                        
                    with ui.row().classes('w-full justify-between items-center'):
                        ui.label("Modified:").classes('text-slate-400 font-medium')
                        ui.label(mtime).classes('text-slate-200')
        
            with ui.column().classes('w-full gap-2 mt-auto'):
                ui.button(
                    "Keep File" if is_selected else "Mark for Deletion", 
                    icon="check_circle" if is_selected else "delete_sweep",
                    color="secondary" if is_selected else "danger",
                    on_click=lambda: toggle_preview_selection(path_str)
                ).classes('w-full py-2 font-bold')
                
                with ui.row().classes('w-full gap-2'):
                    ui.button("Open Image", icon="launch", on_click=lambda: open_file_natively(path)).classes('flex-1 text-xs')
                    ui.button("Show Folder", icon="folder", on_click=lambda: open_folder_natively(path)).classes('flex-1 text-xs')


def render_folders_list():
    folders_list_container.clear()
    
    if not state["folders"]:
        with folders_list_container:
            ui.label("No folders selected").classes('text-sm text-slate-400 italic')
        return
        
    with folders_list_container:
        with ui.row().classes('w-full gap-2 flex-wrap'):
            for folder in state["folders"]:
                with ui.row().classes('items-center bg-slate-900/60 border border-slate-700/50 px-3 py-1 rounded-xl gap-2'):
                    ui.icon('folder', color='indigo').classes('text-sm')
                    ui.label(folder).classes('text-xs text-slate-200 font-medium')
                    ui.button(
                        icon='close', 
                        on_click=lambda _, f=folder: remove_folder(f)
                    ).props('flat round size=xs').classes('text-red-400')


def render():
    render_summary_stats()
    render_groups_list()
    render_preview_panel()
    
    if 'undo_btn' in globals():
        undo_btn.set_visibility(len(state.get("last_deleted", [])) > 0)

# ---------------- SHUTDOWN HOOK ----------------

def on_app_exit():
    empty_trash_to_system()

app.on_shutdown(on_app_exit)

# ---------------- LAYOUT DEFINITION ----------------

ui.add_head_html('''
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;500;600;700&display=swap" rel="stylesheet">
    <style>
        body {
            font-family: 'Outfit', sans-serif;
            background-color: #0f172a;
            color: #f1f5f9;
        }
        ::-webkit-scrollbar {
            width: 8px;
            height: 8px;
        }
        ::-webkit-scrollbar-track {
            background: #1e293b;
        }
        ::-webkit-scrollbar-thumb {
            background: #475569;
            border-radius: 4px;
        }
        ::-webkit-scrollbar-thumb:hover {
            background: #64748b;
        }
        .active-preview-card {
            border-color: #3b82f6 !important;
            box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.5) !important;
            background-color: rgba(30, 58, 138, 0.2) !important;
        }
        .deleted-preview-card {
            border-color: rgba(239, 68, 68, 0.5) !important;
            background-color: rgba(127, 29, 29, 0.2) !important;
        }
        .normal-preview-card {
            border-color: rgba(51, 65, 85, 0.4) !important;
        }
    </style>
''')

# Root layout spans exactly 100vh with no scrollbar on the body, flex layout distributes space.
with ui.column().classes('w-full h-full p-0 gap-4'):
    # Header Card
    with ui.card().classes('w-full bg-slate-800/80 border border-slate-700/50 p-4 rounded-2xl shadow-xl gap-3'):
        with ui.row().classes('w-full justify-between items-center'):
            with ui.row().classes('items-center gap-3'):
                ui.icon('find_in_page', size='2.5rem').classes('text-indigo-400')
                with ui.column().classes('gap-0'):
                    ui.label("Duplicate Finder").classes("text-xl font-bold tracking-tight text-white")
                    ui.label("Stable local duplicate image cleaner").classes("text-xs text-slate-400")
            
            # Action controls
            with ui.row().classes('gap-2'):
                ui.button("Add Folder", icon="create_new_folder", on_click=add_folder).classes(
                    'bg-slate-700 hover:bg-slate-600 text-white rounded-xl'
                )
                ui.button("Clear Folders", icon="clear_all", on_click=clear_folders).classes(
                    'bg-slate-700 hover:bg-slate-600 text-white rounded-xl'
                )
                ui.button("Scan Folders", icon="play_arrow", color="indigo", on_click=lambda: asyncio.create_task(scan(progress, status, context.slot))).classes(
                    'rounded-xl shadow-md'
                )
                ui.button("Cancel Scan", icon="cancel", color="red", on_click=cancel_scan).classes(
                    'rounded-xl'
                )
                
        # Folder list display
        with ui.column().classes('w-full bg-slate-900/50 p-2.5 rounded-xl border border-slate-800 gap-1.5'):
            ui.label("Folders to Scan:").classes('text-[10px] font-bold text-slate-400 uppercase tracking-wider')
            folders_list_container = ui.column().classes('w-full')
            render_folders_list()
            
        # Progress metrics
        with ui.column().classes('w-full gap-1'):
            progress = ui.linear_progress(value=0).classes('w-full rounded-full')
            status = ui.label("Status: Idle").classes('text-xs text-slate-400 italic')

    # Summary Stats Container
    stats_container = ui.row().classes('w-full gap-4')
    render_summary_stats()

    # Filter / Batch operations Card
    with ui.card().classes('w-full bg-slate-800/80 border border-slate-700/50 p-3 rounded-xl shadow-md gap-3'):
        # Filters Row
        with ui.row().classes('w-full gap-4 items-center justify-between'):
            # Text Search
            search_input = ui.input(
                label='Search Files', 
                placeholder='Search by filename...', 
                on_change=lambda e: update_search(e.value)
            ).classes('flex-1 bg-slate-900/40 rounded-xl px-3 border border-slate-700/30 text-white')
            
            # Min File Size Slider
            with ui.column().classes('w-64 gap-1'):
                ui.label("Min File Size").classes("text-[10px] font-bold text-slate-400 uppercase tracking-wider")
                with ui.row().classes('w-full items-center gap-2'):
                    ui.slider(
                        min=0, max=10240, step=100, value=0, 
                        on_change=lambda e: update_min_size(e.value)
                    ).classes('flex-1')
                    size_label = ui.label("All sizes").classes('text-xs text-slate-300 shrink-0 min-w-16 text-right')

            # Thumbnail Size Selector
            ui.select(
                options=['Large', 'Medium', 'Small', 'Text Only'], 
                value='Large', 
                label='Thumbnail Size',
                on_change=lambda e: update_thumbnail_size(e.value)
            ).classes('w-36 bg-slate-900/40 rounded-xl px-3 border border-slate-700/30 text-white').props('dark popup-content-class="bg-slate-800 text-white"')

        # Batch Operations Row
        with ui.row().classes('w-full justify-between items-center pt-2 border-t border-slate-700/30'):
            with ui.row().classes('gap-2'):
                ui.button("Keep Largest", icon="filter_alt", on_click=keep_largest).classes('bg-slate-700/60 hover:bg-slate-700')
                ui.button("Expand All", icon="unfold_more", on_click=expand_all).classes('bg-slate-700/60 hover:bg-slate-700')
                ui.button("Collapse All", icon="unfold_less", on_click=collapse_all).classes('bg-slate-700/60 hover:bg-slate-700')
            
            with ui.row().classes('gap-2'):
                undo_btn = ui.button("Undo Delete", icon="undo", color="amber", on_click=undo_delete).classes('rounded-xl')
                undo_btn.set_visibility(False)
                delete_btn = ui.button("Delete Selected", icon="delete", color="red", on_click=delete_selected).classes('rounded-xl shadow-md')

    # Main Split layout - occupies all remaining screen height, scrolls columns independently
    with ui.row().classes('w-full items-start justify-between'):
        # Left Panel (Duplicates Groups accordion)
        with ui.column().classes('grow-[2] basis-0 h-full bg-slate-900/20 border border-slate-800 rounded-2xl p-4 overflow-y-auto'):
            groups_container = ui.column().classes('w-full gap-4')
            
        # Right Panel (File detail preview)
        with ui.card().classes(
            'sticky top-6 grow w-0 '
            'h-full max-h-[calc(100vh-120px)] '
            'bg-slate-800/80 border border-slate-700/50 rounded-2xl shadow-xl p-4 overflow-hidden'):
            preview_container = ui.column().classes('w-full h-full overflow-y-auto')

# Initial population
render()

ui.run(title="Duplicate Image Finder")