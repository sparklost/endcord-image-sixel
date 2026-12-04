import glob
import logging
import os
import queue
import re
import sys
import threading

from endcord import formatter, peripherals, terminal_utils, tui, utils

EXT_NAME = "Image Sixel"
EXT_VERSION = "0.2.0"
EXT_ENDCORD_VERSION = "1.6.0"
EXT_DESCRIPTION = "An extension that adds drawing discord emoji, profile pictures and inline images using sixel protocol"
EXT_SOURCE = "https://github.com/sparklost/endcord-image-sixel"

try:
    from PIL import Image as pil_image
except ImportError:
    assert True, "This extension works only with endcord level MEDIUM or higher"

SIXEL_HEADER = re.compile(rb'(\x1bP0;1;0q"1;1;\d+;)(\d+)((?:#\d+;2;\d+;\d+;\d+)+)')
IMAGE_SIZES = [16, 20, 22, 24, 28, 32, 40, 44, 48, 56, 60, 64, 80, 96, 100, 128, 160, 240, 254]
logger = logging.getLogger(__name__)


def check_sixel():
    """Check if sixel protocol is supported"""
    response = terminal_utils.query_terminal(b"\x1b[c")
    return "4" in response.split("?")[-1].rstrip("c").split(";")


def check_kitty():
    """Check if kitty protocol is supported"""
    response = terminal_utils.query_terminal(b"\x1b_Gi=1,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\\x1b[c")
    return "OK" in response


def png_to_sixel(path, width, height, colors, kmeans):
    """Convert image to sixel bytes with transparency"""
    height = max(6, height // 6 * 6)   # must be multiple of 6
    try:
        img = pil_image.open(path).convert("RGBA").resize((width, height), pil_image.LANCZOS)
    except Exception:
        return None
    alpha = img.getchannel("A").load()
    indexed = img.convert("RGB").quantize(colors=colors, kmeans=kmeans)
    pixels = indexed.load()
    palette = indexed.getpalette()
    out = ["\033P0;1;0q", f'"1;1;{width};{height}']
    for num in range(len(palette) // 3):
        r, g, b = palette[num * 3:num * 3 + 3]
        out.append(f"#{num};2;{r * 100 // 255};{g * 100 // 255};{b * 100 // 255}")
    for band in range(0, height, 6):
        rows = {}
        for x in range(width):
            for dy in range(min(6, height - band)):
                if alpha[x, band + dy] >= 128:
                    rows.setdefault(pixels[x, band + dy], [0] * width)[x] |= 1 << dy
        for color, bits in rows.items():
            out.append(f"#{color}" + "".join(chr(63 + bit) for bit in bits) + "$")
        out.append("-")
    out.append("\033\\")
    return "".join(out).encode()


def crop_sixel(data, top, bottom):
    """Crop sixel bytes to pixel rows from top to bottom"""
    match = SIXEL_HEADER.match(data)
    parts = data.split(b"-")
    bands = [parts[0][match.end():]] + parts[1:-1]
    first = -(-top // 6)
    last = len(bands) if bottom is None else min(bottom // 6, len(bands))
    if last <= first:
        return None
    header = match.group(1) + str(6 * (last - first)).encode() + match.group(3)
    return header + b"-".join(bands[first:last]) + b"-\033\\"


class Extension:
    """Main extension class"""

    def __init__(self, app):
        self.app = app
        self.tui = app.tui
        self.run = True
        kitty_supported = getattr(self.tui, "kitty_supported", None) or check_kitty()
        if tui.uses_gtkcurses or not check_sixel() or kitty_supported:
            self.run = False
            if kitty_supported:
                logger.warning("Disabling this extension in favor of kitty image protocol")
            else:
                logger.warning("No sixel image protocol support detected in this terminal")
        self.cell_w, self.cell_h = terminal_utils.get_font_size()
        if not self.cell_w:
            self.run = False

        if not self.run:
            del type(self).on_chat_update
            del type(self).on_chat_draw
            del type(self).on_assist
            del type(self).on_extra_window_draw
            del type(self).on_extra_window_remove
            del type(self).on_force_redraw
            return

        # emoji
        self.post_one_reaction_len = len(self.app.config["format_one_reaction"].split("%reaction")[-1])
        self.enable_emoji = self.app.config.get("ext_image_sixel_emoji", True)
        self.sixel_colors_emoji = min(self.app.config.get("ext_image_sixel_emoji_colors", 32), 256)
        self.large_emoji = self.app.config.get("ext_image_sixel_emoji_large", True)
        if self.enable_emoji:
            self.app.placeholder_emoji = True
            self.app.formatter.placeholder_emoji = "  "
            self.app.formatter.large_emoji = self.large_emoji

        # pfp
        self.enable_pfp = self.app.config.get("ext_image_sixel_pfp", True)
        self.sixel_colors_pfp = min(self.app.config.get("ext_image_sixel_pfp_colors", 32), 256)
        self.round = app.config.get("ext_image_sixel_pfp_round", True)
        self.antialias = app.config.get("ext_image_sixel_pfp_antialias", True)
        self.pfp_size = 1
        if self.enable_pfp:
            self.pfp_size = self.shift_formats()
        app.formatter.calculate_lengths()
        app.keep_avatars = True
        self.my_avatar_id = None
        self.image_size = min(self.pfp_size * self.cell_h, self.pfp_size * 2 * self.cell_w)
        self.image_size = min((x for x in IMAGE_SIZES if x >= self.image_size), default=None)
        self.pfp_cache_path = os.path.expanduser(os.path.join(peripherals.cache_path, "pfp-small"))
        self.image_cache_path = os.path.expanduser(os.path.join(peripherals.cache_path, "images"))

        # inline images
        self.enable_inline = self.app.config.get("ext_image_sixel_inline", True) and self.app.config["inline_media"]
        self.sixel_colors_inline = min(self.app.config.get("ext_image_sixel_inline_colors", 32), 256)
        self.inline_media_quality = self.app.config["inline_media_quality"]
        if self.inline_media_quality not in ("lossless", "low", "high"):
            self.inline_media_quality = "low"
        if self.enable_inline:
            self.app.placeholder_images = True
            self.app.formatter.placeholder_images = self.app.config["inline_media_height"]
            self.app.inline_media = False

        self.chat_map = []
        self.assist_data = []
        self.update = threading.Event()
        self.sixels = {}   # image key: sixel bytes, or None while its still downloading
        self.sixels_lock = threading.Lock()
        self.pfp_pos_cache = []
        self.emoji_pos_cache = []
        self.image_pos_cache = {}   # image key: (rel_y, rel_x, h)
        self.assist_pos_cache = []
        self.dirty = set()   # windows that need to be cleared before drawing
        self.keys = {}   # layout of windows when they were last cleared
        self.prev_win_hw = self.tui.screen_hw
        self.prev_assist_type = None
        self.prev_extra_index = None
        self.download_queue = queue.Queue()
        threading.Thread(target=self.downloader, daemon=True).start()
        threading.Thread(target=self.worker, daemon=True).start()


    def shift_formats(self):
        """Make room for pfp in message formats, returns pfp height in rows"""
        app = self.app
        message_shift = app.config.get("ext_image_pfp_format_message_shift", (0, 5))
        format_message = app.config["format_message"]
        app.formatter.format_message = format_message[:message_shift[0]] + (" " * message_shift[1]) + format_message[message_shift[0]:]
        app.formatter.color_message = formatter.shift_formats(app.formatter.color_message, message_shift[0], message_shift[1])
        app.formatter.color_mention_message = formatter.shift_formats(app.formatter.color_mention_message, message_shift[0], message_shift[1])
        if "\n" in app.formatter.format_message:
            grouped_shift = app.config.get("ext_image_pfp_format_message_grouped_shift", (2, 1))
            format_message_grouped = app.config["format_message_grouped"]
            app.formatter.format_message_grouped = format_message_grouped[:grouped_shift[0]] + (" " * grouped_shift[1]) + format_message_grouped[grouped_shift[0]:]
            app.formatter.color_message_grouped = formatter.shift_formats(app.formatter.color_message_grouped, grouped_shift[0], grouped_shift[1])
            app.formatter.color_mention_message_grouped = formatter.shift_formats(app.formatter.color_mention_message_grouped, grouped_shift[0], grouped_shift[1])
            newline_shift = app.config.get("ext_image_pfp_format_newline_shift", (2, 1))
            format_newline = app.config["format_newline"]
            app.formatter.format_newline = format_newline[:newline_shift[0]] + (" " * newline_shift[1]) + format_newline[newline_shift[0]:]
            app.formatter.color_newline = formatter.shift_formats(app.formatter.color_newline, newline_shift[0], newline_shift[1])
            app.formatter.color_mention_newline = formatter.shift_formats(app.formatter.color_mention_newline, newline_shift[0], newline_shift[1])
            pfp_size = 2
        else:
            pfp_size = 1
        app.formatter.calculate_lengths()
        app.keep_avatars = True
        return pfp_size


    def on_main(self):
        """Store my avatar id"""
        self.my_avatar_id = self.app.my_user_data["extra"].get("my_avatar_id")


    def on_chat_update(self, chat, chat_format, chat_map):   # noqa
        """Get new chat map"""
        self.chat_map = chat_map
        self.update.set()


    def on_assist(self, assist_data, assist_type):
        """Get new assist data"""
        if assist_type == 3:
            self.assist_data = assist_data
            self.update.set()
        else:
            self.assist_data = []
            if self.prev_assist_type != assist_type:
                self.prev_assist_type = assist_type
                self.update.set()


    def on_chat_draw(self):
        """Clear chat images if layout changed and draw all of them"""
        if self.tui.disable_drawing:
            return
        if self.prev_win_hw != self.tui.screen_hw:
            self.prev_win_hw = self.tui.screen_hw
            self.redraw_all()
        with self.tui.lock:
            self.clear_window("chat", self.tui.win_chat, self.tui.chat_index)
            self.draw_chat_images()


    def on_extra_window_draw(self):
        """Clear extra window images if layout changed and draw all of them"""
        if not self.tui.win_extra_window or self.tui.disable_drawing:
            return
        if self.tui.extra_index != self.prev_extra_index:
            self.prev_extra_index = self.tui.extra_index
            self.update.set()
            return
        with self.tui.lock:
            self.clear_window("extra", self.tui.win_extra_window, self.tui.extra_index)
            self.draw_assist_images()


    def on_extra_window_remove(self):
        """Forget extra window images when its removed"""
        self.assist_data = []
        self.assist_pos_cache = []
        self.prev_assist_type = None
        self.update.set()


    def on_force_redraw(self):
        """When curses screen.clear(), images are cleared too so redraw them"""
        self.redraw_all()


    def redraw_all(self):
        """Clear all windows and trigger drawing of all images"""
        self.pfp_pos_cache = []
        self.emoji_pos_cache = []
        self.image_pos_cache = {}
        self.assist_pos_cache = []
        self.dirty.update(("chat", "extra"))
        self.update.set()


    def clear_window(self, name, window, index):
        """Clear sixel images from window only when its layout changed"""
        key = (index, window.getmaxyx())
        if name not in self.dirty and self.keys.get(name) == key:
            # flush pending curses output so images are drawn after it
            window.refresh()
            return
        self.dirty.discard(name)
        self.keys[name] = key
        window.redrawwin()
        window.refresh()


    def draw_sixel(self, key, x, y, top=0, bottom=None):
        """Draw converted image at position, optionally cropped to pixel rows from top to bottom"""
        data = self.sixels.get(key)
        if data and (top or bottom is not None):
            data = crop_sixel(data, top, bottom)
        if not data:
            return
        # \0337 is remember cursor, \0338 is restore cursor, \033[y,x]H is move cursor
        os.write(sys.stdout.fileno(), f"\0337\033[{y+1};{x+1}H".encode() + data + b"\0338")


    def draw_chat_images(self, only=None):
        """Draw all visible images in chat, or only the one with this key, tui lock must be held"""
        chat_x = self.tui.win_chat.getbegyx()[1]
        chat_h = self.tui.chat_hw[0]
        subtitle_line = bool(self.tui.win_subtitle_line)
        last_row = chat_h + self.tui.have_title + subtitle_line - 1

        def draw_cropped(key, x, rel_y, h):
            """Draw image h rows tall, cropped by rows hidden above and below the chat"""
            abs_y = chat_h - (rel_y - self.tui.chat_index - self.tui.have_title - subtitle_line + 1)
            cut_top = max(0, subtitle_line + 1 - abs_y)
            cut_bottom = max(0, abs_y + h - 1 - last_row)
            if cut_top + cut_bottom >= h:
                return
            bottom = (h - cut_bottom) * self.cell_h if cut_bottom else None
            self.draw_sixel(key, x, abs_y + cut_top, cut_top * self.cell_h, bottom)

        for rel_y, rel_x, key in self.emoji_pos_cache:
            if only and key != only:
                continue
            draw_cropped(key, chat_x + rel_x, rel_y, 2 if key[0] == "emoji_large" else 1)
        for key, (rel_y, rel_x, h) in self.image_pos_cache.items():
            if only and key != only:
                continue
            draw_cropped(key, chat_x + rel_x, rel_y, h)
        for rel_y, key in self.pfp_pos_cache:
            if only and key != only:
                continue
            draw_cropped(key, chat_x, rel_y, self.pfp_size)


    def draw_assist_images(self, only=None):
        """Draw all visible emoji in extra window, or only the one with this key, tui lock must be held"""
        extra_win_y, extra_win_x = self.tui.win_extra_window.getbegyx()
        h = self.tui.win_extra_window.getmaxyx()[0]
        for y, key, extra_w in self.assist_pos_cache:
            if only and key != only:
                continue
            rel_y = y - self.tui.extra_index
            if rel_y + 1 >= h or rel_y < 0:
                continue
            self.draw_sixel(key, extra_win_x + 1 + 2 * extra_w, extra_win_y + rel_y + 1)


    def request_image(self, key, *args):
        """Queue image for download if its not already requested"""
        with self.sixels_lock:
            if key in self.sixels:
                return
            self.sixels[key] = None
        self.download_queue.put((key, args))


    def get_message_user(self, line_map):
        """Get user id and avatar id of the message on this line"""
        if not line_map[1]:
            return None, None
        try:
            message = self.app.messages[line_map[0]]
        except IndexError:
            return None, None
        user_id = message["user_id"]
        avatar_id = message.get("avatar")
        if not avatar_id and user_id == self.app.my_id:
            avatar_id = self.my_avatar_id
        return user_id, avatar_id


    def get_pfp_path(self, user_id, avatar_id):
        """Get path of profile picture from cache or download it, rounded if enabled"""
        if not os.path.exists(self.pfp_cache_path):
            os.makedirs(self.pfp_cache_path)
        image_path = utils.search_pfp_cache(self.pfp_cache_path, f"{avatar_id}*", avatar_id)
        if not image_path:
            image_path = self.app.discord.get_pfp(user_id, avatar_id, size=self.image_size, img_type="webp", save_path=self.pfp_cache_path, keepalive=True)
            if image_path and not avatar_id:
                image_path = peripherals.resize_image(image_path, h=self.image_size, w=self.image_size)
        if image_path and self.round:
            try:
                image_path = peripherals.make_round_image(image_path, antialias=self.antialias)
            except Exception as e:
                logger.error(f"Error converting image: {e}")
        return image_path


    def worker(self):
        """Thread that finds visible images, requests missing ones and drops unused ones"""
        while self.run:
            self.update.wait()
            self.update.clear()
            visible = set()
            new_pfp_pos_cache = []
            new_emoji_pos_cache = []
            new_image_pos_cache = {}
            new_assist_pos_cache = []

            chat_w = self.tui.chat_hw[1]
            for rel_y, line_map in enumerate(self.chat_map):
                if not line_map:
                    continue

                # pfp
                if self.enable_pfp:
                    user_id, avatar_id = self.get_message_user(line_map)
                    if user_id:
                        key = ("pfp", avatar_id or user_id)
                        self.request_image(key, user_id, avatar_id)
                        visible.add(key)
                        new_pfp_pos_cache.append((rel_y, key))

                # emoji in chat
                if not self.enable_emoji:
                    iterable = ()
                elif line_map[3]:
                    iterable = line_map[3]
                elif line_map[5] and line_map[5][2]:
                    iterable = line_map[5][2]
                else:
                    iterable = ()
                for emoji in iterable:
                    if line_map[3]:
                        _, rel_x, emoji_id = emoji
                        rel_x -= 1 + self.post_one_reaction_len
                        large = False
                    else:
                        rel_x, end_x, emoji_id = emoji
                        large = self.large_emoji and end_x - rel_x == 4   # upper row of large emoji
                    if not emoji_id or rel_x >= chat_w - 1 or len(emoji_id) < 5:
                        continue
                    key = ("emoji_large" if large else "emoji", emoji_id)
                    self.request_image(key)
                    visible.add(key)
                    new_emoji_pos_cache.append((rel_y, rel_x, key))

                # inline images
                img_pos = line_map[5][5] if self.enable_inline and line_map[5] else None
                if img_pos and len(img_pos) == 4:
                    rel_x, w, embed_idx, h = img_pos
                    try:
                        message = self.app.messages[line_map[0]]
                        embed = message["embeds"][embed_idx]
                    except IndexError:
                        continue
                    message_id = message["id"]
                    image_id = f"{message_id}_{embed_idx}"
                    embed_name = embed["name"]
                    draw = not (embed_name and embed_name.startswith("SPOILER_"))
                    if not draw:
                        draw = 1000 + embed_idx in message.get("spoiled", [])
                    img_h, img_w = embed["hw"]
                    if not draw or img_h == 0 or img_w == 0:
                        continue
                    scale = min(h * self.cell_h / img_h, w * self.cell_w / img_w, 1)
                    img_w = round(img_w * scale)
                    img_h = round(img_h * scale)
                    file_w = img_w
                    file_h = img_h

                    # reuse larger cached image or delete smaller
                    for path in glob.glob(os.path.join(self.image_cache_path, f"{image_id}_*")):
                        try:
                            filename = os.path.splitext(os.path.basename(path))[0]
                            _, _, new_w, new_h = filename.split("_")
                            if int(new_w) >= img_w:
                                file_w = int(new_w)
                                file_h = int(new_h)
                            else:
                                os.remove(path)
                            break   # assuming only one can exist
                        except Exception:
                            pass

                    img_url = embed["proxy_url"]
                    img_quality = "lossless" if "//media." in img_url else self.inline_media_quality
                    if img_url.endswith("&"):
                        img_url += "="
                    if "?" not in img_url:
                        img_url += "?"
                    img_url = f"{img_url}&format=webp&quality={img_quality}&width={file_w}&height={file_h}"
                    img_name = f"{image_id}_{file_w}_{file_h}.webp"
                    key = ("image", image_id)
                    self.request_image(key, img_url, img_name, img_w, img_h)
                    visible.add(key)
                    new_image_pos_cache[key] = (rel_y, rel_x, h)   # topmost line wins

            # emoji in extra window with emoji assist
            if self.enable_emoji and self.tui.win_extra_window:
                h = self.tui.win_extra_window.getmaxyx()[0]
                for num, line in enumerate(self.assist_data):
                    rel_y = num - self.tui.extra_index
                    if rel_y < 0 or not line[1].startswith("<:"):
                        continue
                    if rel_y + 1 >= h:
                        break
                    emoji_id = line[1].split(":")[-1][:-1]
                    extra_w = line[0].startswith("** ")
                    key = ("emoji", emoji_id)
                    self.request_image(key)
                    visible.add(key)
                    new_assist_pos_cache.append((num, key, extra_w))

            # update changed images
            if new_pfp_pos_cache != self.pfp_pos_cache or new_emoji_pos_cache != self.emoji_pos_cache or new_image_pos_cache != self.image_pos_cache:
                self.pfp_pos_cache = new_pfp_pos_cache
                self.emoji_pos_cache = new_emoji_pos_cache
                self.image_pos_cache = new_image_pos_cache
                self.dirty.add("chat")
                self.on_chat_draw()
            if new_assist_pos_cache != self.assist_pos_cache:
                self.assist_pos_cache = new_assist_pos_cache
                self.dirty.add("extra")
                self.on_extra_window_draw()

            # delete unused cache
            with self.sixels_lock:
                for key in [k for k in self.sixels if k not in visible]:
                    del self.sixels[key]


    def downloader(self):
        """Download images, convert them to sixel and draw them"""
        while self.run:
            key, args = self.download_queue.get()

            if key[0] == "pfp":
                image_path = self.get_pfp_path(*args)
                width = height = max(6, self.cell_h * self.pfp_size // 6 * 6)
                sixel_colors = self.sixel_colors_pfp
            elif key[0] == "image":
                img_url, img_name, width, height = args
                image_path = self.app.discord.get_file(img_url, self.image_cache_path, file_name=img_name, cache=True, keepalive=True)
                sixel_colors = self.sixel_colors_inline
            else:
                image_path = self.app.discord.get_emoji(key[1], img_type="png", cache=os.path.join(peripherals.cache_path, "emoji"), keepalive=True)
                large = key[0] == "emoji_large"
                width = self.cell_w * (4 if large else 2)
                height = self.cell_h * (2 if large else 1)
                sixel_colors = self.sixel_colors_emoji

            if not image_path:
                continue
            logger.info((self.cell_w, self.cell_h))
            data = png_to_sixel(image_path, width, height, sixel_colors, 3)
            with self.sixels_lock:
                if not data or key not in self.sixels:
                    continue
                self.sixels[key] = data
            if self.tui.disable_drawing:
                continue

            # draw only the new image, others are already on screen
            with self.tui.lock:
                self.draw_chat_images(only=key)
                if key[0] == "emoji" and self.tui.win_extra_window:
                    self.draw_assist_images(only=key)
