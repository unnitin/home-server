# Parental controls: the toddler profile

A profile for a young child that shows only what a parent has picked. It is an **allow-list that fails closed**: a new movie or show stays invisible to the profile until a parent labels it `Toddler`. A mistake leaves something out, never lets something in. The design is in [mcp-refactor/08-curation.md](mcp-refactor/08-curation.md#the-toddler-profile-decided).

You set this up by hand, once, in Plex and in Jellyfin. No tool can change users or parental controls (those are T3, never exposed).

The label name is generic on purpose: nothing in this repository names the child.

The menu names below are those of Plex Media Server 1.42 and Jellyfin 10.11, the versions on the mini. If your version words them differently, look for the same setting nearby.

---

## Plex

### 1. The profile

1. In Plex Web, signed in as the server owner, open **Settings → Plex Home** (or **Users & Sharing**, depending on the version).
2. **Add a managed user** (a Plex Home member without their own account) for the child's devices. Give it a PIN if the devices are shared.
3. Under **Libraries**, share only **Movies** and **TV Shows** with it. Leave out anything with photos or adult content.

### 2. Restrictions (the allow-list)

Open the managed user's **Restrictions** (the "Restriction profile" set to **Custom**), then:

| Section | Setting | Value |
|---|---|---|
| Movies | Allow only labels | `Toddler` |
| Movies | Maximum allowed rating | `G` |
| TV Shows | Allow only labels | `Toddler` |
| TV Shows | Maximum allowed rating | `TV-Y` |

*Allow only labels* is the allow-list: only items carrying the label are visible. The rating limit is a second lock behind it.

### 3. Check it

Sign in to the profile on one of the child's devices. You should see nothing yet: no item has the label. Label one G-rated movie (below) and refresh: that one movie appears.

---

## Jellyfin

### 1. The profile

1. In Jellyfin, signed in as an administrator, open **Dashboard → Users → +** and create a user for the child's devices. Set a password or an easy PIN if the devices are shared.
2. Under **Access**, allow only the **Movies** and **TV Shows** libraries. Untick "Enable access to all libraries".
3. Under **Profile**, untick "Allow this user to manage the server" and leave remote and media-deletion permissions off.

### 2. Parental control (the allow-list)

Open the user's **Parental control** tab:

| Setting | Value |
|---|---|
| Maximum allowed parental rating | `G` (in the US list; `TV-Y` for shows falls under it) |
| Block items with no or unrecognized rating information | tick every type (Movies, Series, Music, Books, Other) |
| Allow items with tags | `Toddler` |

*Allow items with tags* is the allow-list. Blocking unrated items matters: home videos and anything a provider didn't rate stay hidden unless you label them yourself.

### 3. Check it

Sign in as the new user. Nothing should be visible until an item has the `Toddler` tag.

---

## Adding something to the profile

Label the item in **both** servers. They share the files, not the labels.

| Server | How |
|---|---|
| Plex | The item's **⋯ → Edit → Tags → Labels**: add `Toddler`, then **Save** |
| Jellyfin | The item's **⋯ → Edit metadata → Tags**: add `Toddler`, then **Save** |

Home videos have no rating, so only you can add them. The agent never labels an unrated item.

### What the agent may do with the label (08)

When the movie tools exist, the server enforces these rules whatever the model says:

- It may **propose** `Toddler` only for items rated G (films) or TV-Y (shows), as both Plex and Jellyfin report them. The rules live in `config/homelab.yaml` (`media.access_labels`), and the server checks them itself: an item outside them is refused before any plan exists. It never proposes it for an unrated item, or for one with any of the genres Horror, Thriller, Crime, War or Mystery.
- **Every addition needs your approval**, every time. No saved rule may add it on its own.
- **Removing it needs no approval**, because that only takes something away from the profile.
- The approval message shows the rating, genres, runtime and summary. The agent may add a caution, such as a frightening scene it knows of, but it can never argue that something is safe. Your approval decides.

Until then, labelling is yours alone.

---

## Why an allow-list

A rating ceiling alone lets through anything rated G by mistake, or anything unrated that slips past the "unrated" setting. A label a parent adds item by item can't be added by accident. The rating cap and the unrated block stay on as a second lock.
