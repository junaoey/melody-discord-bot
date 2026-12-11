import logging
import os
from typing import Dict, List

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

from database import ShopDatabase
from melody_client import MelodyAPIClient, MelodyAPIError
from payment import redeem_truemoney_voucher, verify_slipok_qr

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID", "0"))
SHOP_BANNER_URL = os.getenv("SHOP_BANNER_URL", "").strip()
ORDER_LOG_CHANNEL_ID = int(os.getenv("ORDER_LOG_CHANNEL_ID", "0"))

db = ShopDatabase()
melody = MelodyAPIClient()


class TrueMoneyModal(discord.ui.Modal, title="เติมเครดิตผ่านซองอั่งเปา TrueMoney"):
    voucher_link = discord.ui.TextInput(
        label="ลิงก์ซองอั่งเปา TrueMoney Wallet",
        placeholder="https://gift.truemoney.com/campaign/?v=...",
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        ok, amount, msg = await redeem_truemoney_voucher(self.voucher_link.value)
        if not ok:
            await interaction.followup.send(f"❌ {msg}", ephemeral=True)
            return

        new_bal = db.add_balance(interaction.user.id, amount)
        await interaction.followup.send(
            f"✅ {msg}\n💰 เครดิตคงเหลือของคุณ: **{new_bal:,.2f} บาท**",
            ephemeral=True,
        )


class SlipOKModal(discord.ui.Modal, title="เติมเครดิตผ่านสลิปธนาคาร (SlipOK)"):
    qr_data = discord.ui.TextInput(
        label="ข้อมูล QR Code บนสลิปธนาคาร",
        placeholder="วางข้อความ QR จากสลิป (หรือพิมพ์ TEST200 ในโหมดทดสอบ)",
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        ok, amount, msg = await verify_slipok_qr(self.qr_data.value)
        if not ok:
            await interaction.followup.send(f"❌ {msg}", ephemeral=True)
            return

        new_bal = db.add_balance(interaction.user.id, amount)
        await interaction.followup.send(
            f"✅ {msg}\n💰 เครดิตคงเหลือของคุณ: **{new_bal:,.2f} บาท**",
            ephemeral=True,
        )


class TopUpSelectView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=120)

    @discord.ui.button(label="🧧 ซองอั่งเปา TrueMoney", style=discord.ButtonStyle.success)
    async def btn_truemoney(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(TrueMoneyModal())

    @discord.ui.button(label="🏦 เช็กสลิปธนาคาร (SlipOK)", style=discord.ButtonStyle.primary)
    async def btn_slipok(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(SlipOKModal())


async def send_order_log(
    bot_client: commands.Bot,
    buyer: discord.abc.User,
    product_name: str,
    paid_price: float,
    currency: str,
    product_image_url: str,
    order_id: str,
) -> None:
    if not ORDER_LOG_CHANNEL_ID:
        return
    channel = bot_client.get_channel(ORDER_LOG_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot_client.fetch_channel(ORDER_LOG_CHANNEL_ID)
        except Exception:
            return

    embed = discord.Embed(
        title="── ◯ • Order Status",
        color=discord.Color.from_rgb(138, 180, 248),
    )
    embed.add_field(name="ผู้ซื้อ", value=buyer.mention, inline=True)
    embed.add_field(name="สินค้า", value=product_name, inline=True)
    embed.add_field(name="ราคาที่ชำระ", value=f"**{paid_price:,.2f} {currency}**", inline=True)
    embed.add_field(name="สถานะสั่งซื้อ", value="✅ **สำเร็จ**", inline=False)
    if product_image_url:
        embed.set_image(url=product_image_url)
    embed.set_footer(text=f"Order No. {order_id}")

    await channel.send(embed=embed)


class ProductBrowserView(discord.ui.View):
    def __init__(self, products: List[Dict], user_id: int) -> None:
        super().__init__(timeout=300)
        self.products = products
        self.user_id = user_id
        self.index = 0
        self.show_motion = False

        options = []
        for idx, item in enumerate(self.products[:25]):
            name = melody.get_display_name(item)[:90]
            icon = "🟢" if item["available"] else "🔴"
            options.append(
                discord.SelectOption(
                    label=f"{icon} {name}",
                    description=f"ราคา {item['price']:,.2f} {item['currency']}",
                    value=str(idx),
                )
            )
        self.select_menu = discord.ui.Select(placeholder="เลือกสินค้าเพื่อเช็กราคา / สั่งซื้อ...", options=options)
        self.select_menu.callback = self.on_select
        self.add_item(self.select_menu)
        self._sync_buttons()

    def _current(self) -> Dict:
        return self.products[self.index]

    def _sync_buttons(self) -> None:
        item = self._current()
        self.btn_motion.disabled = not bool(item.get("motion_url"))
        self.btn_motion.label = "ภาพนิ่ง" if self.show_motion else "พรีวิว"
        self.btn_buy.disabled = not item["available"]

    def build_embed(self) -> discord.Embed:
        item = self._current()
        name = melody.get_display_name(item)
        balance = db.get_balance(self.user_id)
        item_type = item.get("type_label") or "Discord Profile Gift Link"
        status_text = "🟢 พร้อมจำหน่าย" if item["available"] else "🔴 สินค้าหมด"

        embed = discord.Embed(
            title=f"🛍️ {name}",
            color=discord.Color.green() if item["available"] else discord.Color.red(),
        )
        embed.add_field(name="ประเภท", value=item_type, inline=True)
        embed.add_field(name="ราคาขาย", value=f"**{item['price']:,.2f} {item['currency']}**", inline=True)
        embed.add_field(name="สถานะ", value=status_text, inline=True)
        embed.add_field(name="เครดิตของคุณ", value=f"{balance:,.2f} THB", inline=False)
        embed.set_thumbnail(url=melody.get_image_url(item, motion=self.show_motion))
        embed.set_footer(
            text=f"รายการที่ {self.index + 1}/{len(self.products)} • Product ID: {item['product_id']}"
        )
        return embed

    async def on_select(self, interaction: discord.Interaction) -> None:
        self.index = int(self.select_menu.values[0])
        self.show_motion = False
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def btn_prev(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = (self.index - 1) % len(self.products)
        self.show_motion = False
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def btn_next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = (self.index + 1) % len(self.products)
        self.show_motion = False
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="พรีวิว", style=discord.ButtonStyle.primary)
    async def btn_motion(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.show_motion = not self.show_motion
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="🛒 ซื้อสินค้าอัตโนมัติ", style=discord.ButtonStyle.success)
    async def btn_buy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        item = self._current()
        await interaction.response.defer(ephemeral=True)

        try:
            live = await melody.get_product(item["product_id"])
        except MelodyAPIError as exc:
            await interaction.followup.send(f"❌ ตรวจสอบสินค้าไม่สำเร็จ: {exc}", ephemeral=True)
            return

        if not live.get("available"):
            await interaction.followup.send("❌ สินค้านี้หมดชั่วคราว", ephemeral=True)
            return

        sell_price = float(live["sell_price"])
        currency = live.get("currency", item["currency"])

        ok, remaining = db.deduct_balance(interaction.user.id, sell_price)
        if not ok:
            await interaction.followup.send(
                f"❌ เครดิตไม่เพียงพอ (ต้องการ **{sell_price:,.2f} {currency}** แต่คุณมี **{remaining:,.2f} THB**)",
                ephemeral=True,
            )
            return

        client_order_id = f"dc-{interaction.user.id}-{int(interaction.created_at.timestamp())}"
        try:
            created = await melody.create_purchase(
                product_id=item["product_id"],
                client_order_id=client_order_id,
            )
        except MelodyAPIError as exc:
            db.add_balance(interaction.user.id, sell_price)
            err_hint = (
                "เครดิตร้านค้าไม่เพียงพอ กรุณาแจ้งแอดมิน"
                if exc.code == "INSUFFICIENT_BALANCE"
                else str(exc)
            )
            await interaction.followup.send(
                f"❌ สั่งซื้อไม่สำเร็จ ระบบคืนเครดิตให้แล้ว ({err_hint})", ephemeral=True
            )
            return

        order_id = str(created["order_id"])
        await interaction.followup.send(
            f"⏳ กำลังดำเนินการสั่งซื้อ (Order No. `{order_id}`) กรุณารอสักครู่ ระบบจะส่ง Gift Link เข้า DM ทันทีที่เสร็จสิ้น...",
            ephemeral=True,
        )

        result = await melody.wait_for_order(
            order_id=order_id,
            initial_wait=int(created.get("poll_after_seconds", 15)),
        )
        status = result.get("status")
        name = melody.get_display_name(item)

        if status == "completed" and result.get("gift_links"):
            links_text = "\n".join(result["gift_links"])
            db.log_order(interaction.user.id, item["product_id"], sell_price, links_text)

            await send_order_log(
                bot_client=interaction.client,
                buyer=interaction.user,
                product_name=name,
                paid_price=sell_price,
                currency=currency,
                product_image_url=melody.get_image_url(item, motion=False),
                order_id=order_id,
            )

            try:
                await interaction.user.send(
                    f"🎉 **สั่งซื้อสำเร็จ: {name}**\n"
                    f"Order No. `{order_id}`\n"
                    f"ราคาที่ชำระ: {sell_price:,.2f} {currency}\n"
                    f"🎁 **Gift Link ของคุณ:**\n{links_text}"
                )
                await interaction.followup.send(
                    f"✅ สั่งซื้อ **{name}** สำเร็จ! ส่ง Gift Link เข้าแชทส่วนตัว (DM) แล้ว\nเครดิตคงเหลือ: **{remaining:,.2f} THB**",
                    ephemeral=True,
                )
            except discord.Forbidden:
                await interaction.followup.send(
                    f"✅ สั่งซื้อสำเร็จ แต่ไม่สามารถส่ง DM ได้ (คุณปิดรับข้อความส่วนตัว)\n"
                    f"🎁 **Gift Link ของคุณ:**\n{links_text}",
                    ephemeral=True,
                )
        elif status == "timeout":
            await interaction.followup.send(
                f"⚠️ ออเดอร์ `{order_id}` ใช้เวลานานกว่าปกติ กรุณาแจ้งแอดมินพร้อมเลข `Order No. {order_id}` ครับ",
                ephemeral=True,
            )
        else:
            db.add_balance(interaction.user.id, sell_price)
            reason = result.get("message") or status
            await interaction.followup.send(
                f"❌ ออเดอร์ `{order_id}` ไม่สำเร็จ ({reason}) ระบบคืนเครดิต **{sell_price:,.2f} THB** ให้เรียบร้อยแล้ว",
                ephemeral=True,
            )


class SearchProductModal(discord.ui.Modal, title="ค้นหาสินค้าดิสคอร์ดโปรไฟล์"):
    keyword = discord.ui.TextInput(
        label="พิมพ์ชื่อสินค้าที่ต้องการค้นหา (ไทยหรืออังกฤษ)",
        placeholder="เช่น เอนทิตี้, Clove, Cat, Neon",
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        q = self.keyword.value.strip().lower()
        try:
            prices_map = await melody.get_prices(include="images,names")
        except Exception as exc:
            await interaction.followup.send(f"❌ ดึงข้อมูลสินค้าไม่สำเร็จ: {exc}", ephemeral=True)
            return

        matched = [
            item
            for item in prices_map.values()
            if q in item["name_th"].lower()
            or q in item["name_en"].lower()
            or q in item["product_id"].lower()
        ]
        if not matched:
            await interaction.followup.send(f"ไม่พบสินค้าที่ตรงกับคำว่า `{self.keyword.value}` ครับ", ephemeral=True)
            return

        view = ProductBrowserView(matched, interaction.user.id)
        await interaction.followup.send(embed=view.build_embed(), view=view, ephemeral=True)


class ShopPanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.select(
        placeholder="เลือกวิธีค้นหาสินค้าดิสคอร์ดโปรไฟล์",
        custom_id="shop:search_mode",
        row=0,
        options=[
            discord.SelectOption(
                label="ค้นหาจากชื่อสินค้า",
                description="พิมพ์ชื่อกรอบโปรไฟล์หรือเอฟเฟกต์ที่ต้องการ",
                emoji="🔍",
                value="search_name",
            ),
            discord.SelectOption(
                label="เลือกดูตามหมวดหมู่ / รายการทั้งหมด",
                description="เปิดดูรายการสินค้าและราคาทั้งหมดในร้าน",
                emoji="📂",
                value="browse_all",
            ),
        ],
    )
    async def select_search_mode(
        self, interaction: discord.Interaction, select: discord.ui.Select
    ) -> None:
        choice = select.values[0]
        if choice == "search_name":
            await interaction.response.send_modal(SearchProductModal())
            return

        await interaction.response.defer(ephemeral=True)
        try:
            prices_map = await melody.get_prices(include="images,names")
        except Exception as exc:
            await interaction.followup.send(f"❌ ดึงข้อมูลสินค้าไม่สำเร็จ: {exc}", ephemeral=True)
            return

        products = list(prices_map.values())
        if not products:
            await interaction.followup.send("ยังไม่มีรายการสินค้าในขณะนี้", ephemeral=True)
            return

        view = ProductBrowserView(products, interaction.user.id)
        await interaction.followup.send(embed=view.build_embed(), view=view, ephemeral=True)

    @discord.ui.button(
        label="🍀 เติมเครดิต",
        style=discord.ButtonStyle.success,
        custom_id="shop:topup",
        row=1,
    )
    async def btn_topup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "กรุณาเลือกช่องทางการเติมเครดิตด้านล่างครับ:",
            view=TopUpSelectView(),
            ephemeral=True,
        )

    @discord.ui.button(
        label="👾 เช็คเครดิต",
        style=discord.ButtonStyle.primary,
        custom_id="shop:balance",
        row=1,
    )
    async def btn_balance(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        bal = db.get_balance(interaction.user.id)
        await interaction.response.send_message(
            f"👾 เครดิตคงเหลือของคุณคือ **{bal:,.2f} บาท**",
            ephemeral=True,
        )


class ShopBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        self.add_view(ShopPanelView())
        await self.tree.sync()

    async def close(self) -> None:
        await melody.close()
        await super().close()


bot = ShopBot()


@bot.tree.command(name="setup_shop", description="ส่งแผงหน้าร้านค้าหลักในห้องนี้ (เฉพาะแอดมิน)")
async def setup_shop(interaction: discord.Interaction) -> None:
    if ADMIN_USER_ID and interaction.user.id != ADMIN_USER_ID:
        await interaction.response.send_message("❌ คำสั่งนี้สำหรับแอดมินเท่านั้น", ephemeral=True)
        return

    embed = discord.Embed(
        title="──  ♡﹒ กรอบโปรไฟล์ Gift Link ออโต้ ♪",
        description=(
            "• ส่งเป็นลิงก์ของขวัญ (Gift Link) อัตโนมัติทันที\n"
            "• กดรับเอง หรือส่งต่อเป็นของขวัญให้เพื่อนก็ได้\n"
            "• บัญชีไม่มีไนโตร (Nitro) ก็สามารถใช้งานได้\n"
            "• ของอยู่ถาวร ไม่ต้องให้รหัสผ่าน ไม่ต้องเข้าไอดี"
        ),
        color=discord.Color.from_rgb(255, 182, 193),
    )
    if SHOP_BANNER_URL:
        embed.set_image(url=SHOP_BANNER_URL)

    await interaction.channel.send(embed=embed, view=ShopPanelView())
    await interaction.response.send_message("✅ ติดตั้งหน้าร้านเรียบร้อยแล้ว", ephemeral=True)


@bot.tree.command(name="admin_topup", description="เพิ่มเครดิตให้ลูกค้า (เฉพาะแอดมิน)")
@app_commands.describe(member="ลูกค้าที่ต้องการเติมเครดิต", amount="จำนวนเงิน (บาท)")
async def admin_topup(interaction: discord.Interaction, member: discord.Member, amount: float) -> None:
    if ADMIN_USER_ID and interaction.user.id != ADMIN_USER_ID:
        await interaction.response.send_message("❌ คำสั่งนี้สำหรับแอดมินเท่านั้น", ephemeral=True)
        return

    new_bal = db.add_balance(member.id, amount)
    await interaction.response.send_message(
        f"✅ เพิ่มเครดิตให้ {member.mention} จำนวน **{amount:,.2f} บาท** (ยอดใหม่: **{new_bal:,.2f} บาท**)",
        ephemeral=True,
    )


@bot.tree.command(name="melody_balance", description="เช็กเครดิตคงเหลือบนเว็บ Melody191 (เฉพาะแอดมิน)")
async def melody_balance(interaction: discord.Interaction) -> None:
    if ADMIN_USER_ID and interaction.user.id != ADMIN_USER_ID:
        await interaction.response.send_message("❌ คำสั่งนี้สำหรับแอดมินเท่านั้น", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    try:
        bal = await melody.get_balance()
        await interaction.followup.send(
            f"🏦 **เครดิต Melody191 คงเหลือ:** `{bal['balance']:,.2f} {bal['currency']}`",
            ephemeral=True,
        )
    except MelodyAPIError as exc:
        await interaction.followup.send(f"❌ เช็กยอดไม่สำเร็จ: {exc}", ephemeral=True)


@bot.tree.command(name="melody_orders", description="ดูประวัติออเดอร์ล่าสุดบน Melody191 (เฉพาะแอดมิน)")
async def melody_orders(interaction: discord.Interaction) -> None:
    if ADMIN_USER_ID and interaction.user.id != ADMIN_USER_ID:
        await interaction.response.send_message("❌ คำสั่งนี้สำหรับแอดมินเท่านั้น", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    try:
        data = await melody.list_orders(page=1, limit=5)
        orders = data.get("orders") or []
        if not orders:
            await interaction.followup.send("ยังไม่มีประวัติออเดอร์", ephemeral=True)
            return

        lines = [
            f"• `{o['order_id']}` | {o['product']['name']} | **{o['status']}** | {o['amount']} {o['currency']}"
            for o in orders
        ]
        await interaction.followup.send("📋 **ออเดอร์ล่าสุด 5 รายการ:**\n" + "\n".join(lines), ephemeral=True)
    except MelodyAPIError as exc:
        await interaction.followup.send(f"❌ ดึงประวัติออเดอร์ไม่สำเร็จ: {exc}", ephemeral=True)


if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("กรุณาใส่ DISCORD_TOKEN ในไฟล์ .env")
    bot.run(DISCORD_TOKEN)
