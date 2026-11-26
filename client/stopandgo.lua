-- StopAndGo: browse a remote media directory and play it with mpv.

local mp = require("mp")
local options = require("mp.options")
local utils = require("mp.utils")

local opts = {
    api_url = "http://127.0.0.1:8765/api/files",
    clips_api_url = "",
    token = "",
    key = "Ctrl+b",
    timeout = 10,
    rows = 8,
    open_on_start = false,
}
options.read_options(opts, "stopandgo")

local state = {
    visible = false,
    loading = false,
    files = {},
    -- Rows shown at the top level: movies plus one folder per show.
    entries = {},
    -- The open show folder, or nil at the top level.
    folder = nil,
    top_selected = 1,
    folder_selections = {},
    selected = 1,
    error = nil,
    hidden = 0,
    library = "movies",
    selections = { movies = 1, clips = 1 },
    request_id = 0,
}

local overlay = mp.create_osd_overlay("ass-events")
overlay.res_x = 1280
overlay.res_y = 720
overlay.z = 1000
local mono_font = package.config:sub(1, 1) == "\\" and "\\fnConsolas" or "\\fnMenlo"

local browser_bindings = {
    { "UP", "stopandgo-up" },
    { "DOWN", "stopandgo-down" },
    { "PGUP", "stopandgo-page-up" },
    { "PGDWN", "stopandgo-page-down" },
    { "HOME", "stopandgo-home" },
    { "END", "stopandgo-end" },
    { "ENTER", "stopandgo-play" },
    { "KP_ENTER", "stopandgo-play-keypad" },
    { "ESC", "stopandgo-close" },
    { "BS", "stopandgo-back" },
    { "LEFT", "stopandgo-back-left" },
    { "r", "stopandgo-refresh" },
    { "TAB", "stopandgo-library-tab" },
    { "c", "stopandgo-library-c" },
}

local function clamp(value, minimum, maximum)
    return math.max(minimum, math.min(maximum, value))
end

local function ass_escape(value)
    return tostring(value):gsub("\\", "\\e"):gsub("{", "\\{"):gsub("}", "\\}")
end

local function human_size(bytes)
    local units = { "B", "KiB", "MiB", "GiB", "TiB" }
    local value = tonumber(bytes) or 0
    local unit = 1
    while value >= 1024 and unit < #units do
        value = value / 1024
        unit = unit + 1
    end
    if unit == 1 then
        return string.format("%d %s", value, units[unit])
    end
    return string.format("%.1f %s", value, units[unit])
end

local function human_duration(seconds)
    local value = math.floor(tonumber(seconds) or 0)
    if value <= 0 then
        return ""
    end
    if value < 60 then
        return string.format("%ds", value)
    end
    local hours = math.floor(value / 3600)
    local minutes = math.floor((value % 3600) / 60)
    if hours > 0 then
        return string.format("%dh %02dm", hours, minutes)
    end
    return string.format("%dm", minutes)
end

local function resolution_label(item)
    local width = tonumber(item.width) or 0
    local height = tonumber(item.height) or 0
    if width >= 3800 or height >= 2000 then
        return "4K"
    elseif width >= 1900 or height >= 1000 then
        return "1080p"
    elseif width >= 1200 or height >= 700 then
        return "720p"
    elseif height > 0 then
        return tostring(height) .. "p"
    end
    return ""
end

local function truncate(value, limit)
    local text = tostring(value or "")
    if #text <= limit then
        return text
    end
    return text:sub(1, limit - 1) .. "…"
end

local function rectangle(x1, y1, x2, y2, color, alpha)
    return string.format(
        "{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H%s&\\1a&H%s&\\p1}m %d %d l %d %d %d %d %d %d{\\p0}",
        color, alpha or "00", x1, y1, x2, y1, x2, y2, x1, y2
    )
end

local function label(x, y, alignment, style, value)
    return string.format(
        "{\\pos(%d,%d)\\an%d\\bord0\\shad0%s}%s",
        x, y, alignment, style or "", ass_escape(value)
    )
end

local function item_metadata(item)
    local parts = {}
    if item.created and item.created ~= "" then table.insert(parts, item.created) end
    local duration = human_duration(item.duration)
    local resolution = resolution_label(item)
    if duration ~= "" then table.insert(parts, duration) end
    if resolution ~= "" then table.insert(parts, resolution) end
    if item.video_codec and item.video_codec ~= "" then table.insert(parts, item.video_codec) end
    table.insert(parts, human_size(item.size))
    return table.concat(parts, "   ")
end

local function episode_code(item, width)
    local episode = tonumber(item.episode) or 0
    local season = tonumber(item.season)
    if season then
        return string.format("S%02dE%02d", season, episode)
    end
    return string.format("E%0" .. width .. "d", episode)
end

local function file_sort_key(item)
    return tostring(item.title or item.name or ""):lower() .. "\0" .. tostring(item.path or "")
end

local function compare_episodes(a, b)
    local season_a, season_b = tonumber(a.season) or 0, tonumber(b.season) or 0
    if season_a ~= season_b then
        return season_a < season_b
    end
    local episode_a, episode_b = tonumber(a.episode) or 0, tonumber(b.episode) or 0
    if episode_a ~= episode_b then
        return episode_a < episode_b
    end
    return tostring(a.path or "") < tostring(b.path or "")
end

-- Fold episodes (files the server tagged with show/episode) into one folder
-- row per show. A "show" with a single file stays a normal row.
local function build_entries(files)
    local entries = {}
    if state.library ~= "movies" then
        for _, item in ipairs(files) do
            table.insert(entries, { kind = "file", item = item, sort_key = file_sort_key(item) })
        end
        return entries
    end

    local shows, order = {}, {}
    for _, item in ipairs(files) do
        if type(item.show) == "string" and item.show ~= "" and tonumber(item.episode) then
            local key = item.show:lower()
            local show = shows[key]
            if not show then
                show = { kind = "show", key = key, title = item.show, episodes = {} }
                shows[key] = show
                table.insert(order, show)
            end
            table.insert(show.episodes, item)
        else
            table.insert(entries, { kind = "file", item = item, sort_key = file_sort_key(item) })
        end
    end

    for _, show in ipairs(order) do
        if #show.episodes == 1 then
            local item = show.episodes[1]
            table.insert(entries, { kind = "file", item = item, sort_key = file_sort_key(item) })
        else
            table.sort(show.episodes, compare_episodes)
            local seasons, width = {}, 2
            show.season_count = 0
            for _, item in ipairs(show.episodes) do
                local season = tonumber(item.season)
                if season and not seasons[season] then
                    seasons[season] = true
                    show.season_count = show.season_count + 1
                end
                if (tonumber(item.episode) or 0) >= 100 then
                    width = 3
                end
            end
            show.rows = {}
            for _, item in ipairs(show.episodes) do
                table.insert(show.rows, { kind = "episode", item = item, code = episode_code(item, width) })
            end
            show.sort_key = show.key .. "\0"
            table.insert(entries, show)
        end
    end

    table.sort(entries, function(a, b) return a.sort_key < b.sort_key end)
    return entries
end

local function current_list()
    return state.folder and state.folder.rows or state.entries
end

local function show_metadata(show)
    local text = string.format("%d episodes", #show.episodes)
    if show.season_count > 1 then
        text = string.format("%d seasons   %s", show.season_count, text)
    end
    return text
end

local function draw()
    if not state.visible then
        return
    end

    local tabs = state.library == "movies" and "[movies]   clips" or "movies   [clips]"
    if state.folder then
        tabs = "movies / " .. truncate(state.folder.title, 50)
    end
    local list = current_list()
    local events = {
        rectangle(120, 82, 1160, 638, "111111", "18"),
        label(158, 116, 7, mono_font .. "\\fs25\\b1\\1c&HEAEAEA&", tabs),
    }
    if state.loading then
        table.insert(events, label(158, 166, 7, mono_font .. "\\fs19\\1c&H999999&", "scanning..."))
    elseif state.error then
        table.insert(events, label(158, 166, 7, mono_font .. "\\fs19\\1c&H8888DD&", truncate(state.error, 84)))
        table.insert(events, label(158, 205, 7, mono_font .. "\\fs16\\1c&H888888&", "tab switch    r retry    esc close"))
    elseif #list == 0 then
        local empty_text = state.library == "clips" and "no clips yet" or "no playable files"
        table.insert(events, label(158, 166, 7, mono_font .. "\\fs19\\1c&HAAAAAA&", empty_text))
        table.insert(events, label(158, 205, 7, mono_font .. "\\fs16\\1c&H777777&", "tab switch    r rescan    esc close"))
    else
        local rows = clamp(tonumber(opts.rows) or 8, 3, 8)
        local first = clamp(state.selected - math.floor(rows / 2), 1, math.max(1, #list - rows + 1))
        local last = math.min(#list, first + rows - 1)
        local count_text
        if state.folder then
            count_text = show_metadata(state.folder)
        elseif state.library == "clips" then
            count_text = string.format("%d clips", #list)
        else
            local show_count = 0
            for _, entry in ipairs(list) do
                if entry.kind == "show" then show_count = show_count + 1 end
            end
            count_text = string.format("%d movies", #list - show_count)
            if show_count > 0 then
                count_text = count_text .. string.format("   %d shows", show_count)
            end
        end
        if state.hidden > 0 and not state.folder then
            count_text = count_text .. string.format("   %d skipped", state.hidden)
        end
        table.insert(events, label(1120, 118, 9, mono_font .. "\\fs15\\1c&H777777&", count_text))
        table.insert(events, rectangle(155, 148, 1125, 150, "303030", "00"))
        for index = first, last do
            local entry = list[index]
            local item = entry.item
            local row = index - first
            local y1 = 166 + row * 50
            local selected = index == state.selected
            if selected then
                table.insert(events, rectangle(150, y1, 1130, y1 + 42, "323232", "00"))
            end
            local title, metadata
            if entry.kind == "show" then
                title = entry.title .. "/"
                metadata = show_metadata(entry)
            elseif entry.kind == "episode" then
                title = entry.code
                if item.episode_title and item.episode_title ~= "" then
                    title = title .. "  " .. item.episode_title
                end
                metadata = item_metadata(item):lower()
            else
                title = item.title or item.name or "Untitled"
                if item.year and item.year ~= "" then
                    title = title .. "  (" .. item.year .. ")"
                end
                metadata = item_metadata(item):lower()
            end
            local title_color = selected and "&HFFFFFF&" or "&HCCCCCC&"
            local meta_color = selected and "&HBBBBBB&" or "&H777777&"
            local marker = selected and ">" or " "
            table.insert(events, label(168, y1 + 21, 4,
                mono_font .. "\\fs19\\b" .. (selected and "1" or "0") .. "\\1c" .. title_color,
                marker .. "  " .. truncate(title, 49)))
            table.insert(events, label(1110, y1 + 21, 6,
                mono_font .. "\\fs15\\1c" .. meta_color, metadata))
        end
        table.insert(events, rectangle(155, 586, 1125, 588, "303030", "00"))
        table.insert(events, label(158, 610, 4, mono_font .. "\\fs14\\1c&H777777&",
            state.folder and "up/down move    enter play    bksp back    r reload    esc close"
                or "up/down move    enter open/play    tab switch    r reload    esc close"))
        table.insert(events, label(1120, 610, 6, mono_font .. "\\fs14\\1c&H666666&",
            string.format("%d/%d", state.selected, #list)))
    end
    overlay.data = table.concat(events, "\n")
    overlay:update()
end

local function close_browser()
    state.visible = false
    for _, binding in ipairs(browser_bindings) do
        mp.remove_key_binding(binding[2])
    end
    overlay:remove()
end

local function move_selection(amount)
    local list = current_list()
    if #list == 0 then
        return
    end
    state.selected = clamp(state.selected + amount, 1, #list)
    draw()
end

local function open_folder(show)
    state.top_selected = state.selected
    state.folder = show
    state.selected = clamp(state.folder_selections[show.key] or 1, 1, #show.rows)
    draw()
end

local function go_back()
    if not state.folder then
        return
    end
    state.folder_selections[state.folder.key] = state.selected
    state.folder = nil
    state.selected = clamp(state.top_selected, 1, math.max(1, #state.entries))
    draw()
end

local function play_selected()
    local entry = current_list()[state.selected]
    if not entry then
        return
    end
    if entry.kind == "show" then
        open_folder(entry)
        return
    end
    local item = entry.item
    if not item or not item.url then
        return
    end
    if state.folder then
        state.folder_selections[state.folder.key] = state.selected
    end
    close_browser()
    mp.commandv("loadfile", item.url, "replace")
end

local function refresh()
    state.request_id = state.request_id + 1
    local request_id = state.request_id
    state.loading = true
    state.error = nil
    draw()

    local args = {
        "curl",
        "--fail",
        "--silent",
        "--show-error",
        "--location",
        "--max-time", tostring(opts.timeout),
        "--header", "Accept: application/json",
    }
    if opts.token ~= "" then
        table.insert(args, "--header")
        table.insert(args, "Authorization: Bearer " .. opts.token)
    end
    local endpoint = opts.api_url
    if state.library == "clips" then
        endpoint = opts.clips_api_url
        if endpoint == "" then
            endpoint = opts.api_url:gsub("/api/files/?$", "/api/clips")
        end
    end
    table.insert(args, endpoint)

    mp.command_native_async({
        name = "subprocess",
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
        args = args,
    }, function(success, result, error_message)
        if not state.visible or request_id ~= state.request_id then
            return
        end
        state.loading = false
        if not success or not result or result.status ~= 0 then
            local detail = result and result.stderr or error_message or "request failed"
            state.error = "Could not load library: " .. tostring(detail):gsub("%s+$", "")
            draw()
            return
        end

        local body, parse_error = utils.parse_json(result.stdout)
        if not body or type(body.files) ~= "table" then
            state.error = "Server returned invalid JSON: " .. tostring(parse_error or "missing files")
            draw()
            return
        end
        state.files = body.files
        state.hidden = tonumber(body.hidden) or 0
        state.entries = build_entries(state.files)
        if state.folder then
            -- Re-attach to the same show after a reload, if it still exists.
            local key = state.folder.key
            state.folder = nil
            for _, entry in ipairs(state.entries) do
                if entry.kind == "show" and entry.key == key then
                    state.folder = entry
                    break
                end
            end
        end
        state.selected = clamp(state.selected, 1, math.max(1, #current_list()))
        draw()
    end)
end

local function switch_library()
    state.selections[state.library] = state.folder and state.top_selected or state.selected
    state.library = state.library == "movies" and "clips" or "movies"
    state.selected = state.selections[state.library] or 1
    state.folder = nil
    state.files = {}
    state.entries = {}
    state.hidden = 0
    refresh()
end

local function add_browser_bindings()
    mp.add_forced_key_binding("UP", "stopandgo-up", function() move_selection(-1) end, { repeatable = true })
    mp.add_forced_key_binding("DOWN", "stopandgo-down", function() move_selection(1) end, { repeatable = true })
    mp.add_forced_key_binding("PGUP", "stopandgo-page-up", function() move_selection(-(tonumber(opts.rows) or 12)) end, { repeatable = true })
    mp.add_forced_key_binding("PGDWN", "stopandgo-page-down", function() move_selection(tonumber(opts.rows) or 12) end, { repeatable = true })
    mp.add_forced_key_binding("HOME", "stopandgo-home", function() state.selected = 1; draw() end)
    mp.add_forced_key_binding("END", "stopandgo-end", function() state.selected = math.max(1, #current_list()); draw() end)
    mp.add_forced_key_binding("ENTER", "stopandgo-play", play_selected)
    mp.add_forced_key_binding("KP_ENTER", "stopandgo-play-keypad", play_selected)
    mp.add_forced_key_binding("ESC", "stopandgo-close", close_browser)
    mp.add_forced_key_binding("BS", "stopandgo-back", go_back)
    mp.add_forced_key_binding("LEFT", "stopandgo-back-left", go_back)
    mp.add_forced_key_binding("r", "stopandgo-refresh", refresh)
    mp.add_forced_key_binding("TAB", "stopandgo-library-tab", switch_library)
    mp.add_forced_key_binding("c", "stopandgo-library-c", switch_library)
end

local function toggle_browser()
    if state.visible then
        close_browser()
        return
    end
    state.visible = true
    add_browser_bindings()
    refresh()
end

mp.add_key_binding(opts.key, "stopandgo-browser", toggle_browser)

-- Keep accidental keyboard fast-forwarding from skipping through movies.
-- Timeline clicks still seek normally because this only overrides the key.
mp.add_forced_key_binding("RIGHT", "stopandgo-disable-right-seek", function() end)

if opts.open_on_start then
    mp.add_timeout(0, toggle_browser)
end
