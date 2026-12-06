# Ration Pack – Home Assistant add-on

A small web app for the family emergency ration pack. It runs inside Home Assistant on the N100. You open it from the HA sidebar, or from the HA companion app on your phone (that works away from home through Nabu Casa too).

**What it does**

| Feature | Where |
|---|---|
| Stock list with quantities, category and pack size | **Stock** tab (search and filter) |
| Best before / use-by dates, plus rotation date and worst-case date | On every item card |
| What needs rotating now, and what's due in the next 30 days | **Rotate** tab, and the badges at the top of the screen |
| Remove old stock (*Used 1*, *Used…*, *Remove all*) and edit or delete lines | Buttons on each card |
| Add new stock from two photos: the product/barcode and the date | **Add** tab |
| Shopping list of replacements, with barcodes | **Shop** tab |
| WhatsApp reminders (daily or weekly) sent through your Home Assistant WhatsApp integration, and/or any HA notify service | Add-on Configuration |
| Sensors and a card for the OFFICE dashboard | `home-assistant/office_dashboard_card.yaml` |

The add-on starts with all 40 lines from `Sainsburys_Emergency_Rations_Inventory.xlsx`, including the dates read from the photos on 5 Dec 2026.

---

## 1. Install

1. Copy the **`rations`** folder into the **`/addons`** share on Home Assistant. You can use the Samba share (`\\homeassistant.local\addons`), Studio Code Server or the File editor add-on. You should end up with `/addons/rations/config.yaml`.
2. In HA go to **Settings → Add-ons → Add-on Store**. Open the **⋮** menu, choose **Check for updates**, then refresh the page.
3. A **Local add-ons** section now appears. Open **Ration Pack** and click **Install**. HA builds it on the N100, which takes a few minutes the first time.
4. On the **Info** tab, turn on **Start on boot** and **Show in sidebar**, then click **Start**.
5. **Ration Pack** now appears in the sidebar, on desktop and in the companion app.

> Leave the *Network* port 8099 blank. The app is meant to be reached through the HA sidebar, which uses your normal HA login. If you open the port, anyone on your network can see and change the stock list without signing in.

## 2. Configure (Ration Pack → Configuration tab)

| Option | What to enter |
|---|---|
| `anthropic_api_key` | Turns on photo recognition, which reads the product name, barcode and date from your photos. Create a key at console.anthropic.com. Each scan costs about a penny. If you leave this blank, the barcode is still read on the phone and you type the rest. |
| `vision_model` | Leave as `claude-sonnet-5-5`. |
| `whatsapp_targets` | The numbers to message, one per line, e.g. `+447700900123`. Reminders go out through Home Assistant's WhatsApp integration, using the same `whatsapp.send_message` action as your UPS alerts, so nothing else needs setting up. To include someone else, add their number on a new line. A WhatsApp group ID also works. |
| `whatsapp_account` | Leave blank. You have one WhatsApp account in HA, so the integration picks it automatically. If you ever add a second account, enter the number to send from, e.g. `447700900123`. |
| `ha_notify_service` | Optional. A second channel, e.g. `mobile_app_galaxy_s25_ultra`, for a companion-app push as well as WhatsApp. |
| `reminder_frequency` | `weekly` (a summary, even when everything is fine), `daily` (only sent when something is due) or `off`. |
| `reminder_weekday` / `reminder_time` | When the reminder is sent, e.g. `mon` at `08:00`. |
| `warn_days_ahead` | How far ahead counts as "due soon". The default is 30 days. |

Save, restart the add-on, then open **More → Send test reminder** to check WhatsApp is working.

## 3. Using it on your phone

* **Rotate** opens first. It lists what to move into the kitchen and replace, and what's due soon.
* **Used 1 / Used… / Remove all** take items out of stock, and each change is logged under **More → Recent activity**. When a line reaches zero it disappears. It also shows on the **Shop** tab while it's due, so you know to buy a replacement.
* **Add → 1. Product & barcode → 2. Date → Read photos.** The app fills in the form. Check it, especially the date if it was flagged, then tap **Add to ration pack**.
  * If the barcode matches something already in the pack, the name, category and shelf rules are copied from that line.
  * If the date also matches an existing line, the quantity is added to that line instead of creating a new one.
  * If the pack shows a **use by** date, no worst-case extension is applied, because use-by is a safety date.
* **Edit** lets you change any field, including the rotation lead time and the worst-case allowance in months.

## 4. OFFICE dashboard (Galaxy Tab A9)

The add-on writes these sensors every 5 minutes and after every change:

| Entity | State |
|---|---|
| `sensor.ration_pack_status` | `OK` / `Due soon` / `Action needed`. Its attributes list the items to rotate now, the items due soon, and the items with no date recorded. |
| `sensor.ration_pack_rotate_now` | Number of items to rotate now |
| `sensor.ration_pack_due_soon` | Number of items due within `warn_days_ahead` |
| `sensor.ration_pack_next_rotation` | Date of the next rotation (attribute `item`) |
| `sensor.ration_pack_units` | Units in stock |
| `sensor.ration_pack_water` | Litres of water stored |

To add the card: open the OFFICE dashboard, choose **Edit → Add card → Manual**, and paste `home-assistant/office_dashboard_card.yaml`. Tapping the card opens the app full screen on the tablet.

If you also want a push notification on your phone from HA, use `home-assistant/rations_automation.yaml`. Change `notify.mobile_app_…` to your phone's notify service first.

> The add-on talks to Home Assistant through the Supervisor (`homeassistant_api: true`). You don't need to create a token.

> These sensors are pushed by the add-on rather than defined in YAML. After an HA restart they show as unavailable for up to 5 minutes, until the next update.

## 5. Shelf-life rules (same as the spreadsheet)

| Rule | Rotate before the date | Worst case after the date |
|---|---|---|
| Low-acid tin (meat, fish, veg, beans, pasta, soup) | 3 months | +24 months |
| High-acid tin/jar (fruit, tomato, pickles) | 3 months | +12 months |
| Dry rice / pasta | 3 months | +12 months |
| Bottled water | 3 months | +12 months |
| Dried fruit, spreads, drink powder, pot noodles | 1 month | +6 months |
| Biscuits, dry bars, microwave rice | 1 month | +3 months |
| Soft-baked bars, UHT milk | 1 month | +1 month |
| Self-stored tap water | 0 (replace every 6 months) | +6 months, boiled or treated |
| Use-by dated food | 0 | none |

Worst-case dates are for emergency use only, with undamaged packaging. Throw away any tin that is bulging, leaking, badly dented on a seam or deeply rusted, whatever its date.

## 6. Data and backups

Your stock is kept in the add-on's `/data` folder as `stock.json` and `history.json`, so it's included in your normal HA backups. Updating or rebuilding the add-on doesn't reset it. Uninstalling it does delete the data – it then starts again from the seed list.

## Files

```
rations/                    ← copy this folder to /addons
  config.yaml               add-on definition (ingress, options)
  Dockerfile, build.yaml, requirements.txt, run.sh
  app/main.py               web server, rotation logic, recognition, reminders, HA sensors
  app/static/index.html     the phone app
  app/seed.json             stock from the spreadsheet
home-assistant/
  office_dashboard_card.yaml
  rations_automation.yaml   optional phone notification
```
