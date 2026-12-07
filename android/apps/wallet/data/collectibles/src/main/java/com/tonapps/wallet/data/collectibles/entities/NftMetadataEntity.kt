package com.tonapps.wallet.data.collectibles.entities

import android.os.Parcelable
import android.util.Base64
import com.tonapps.log.L
import io.JsonAny
import kotlinx.parcelize.IgnoredOnParcel
import kotlinx.parcelize.Parcelize

@Parcelize
data class NftMetadataEntity(
    val strings: HashMap<String, String>,
    val buttons: List<Button>,
    val attributes: List<Attribute> = emptyList()
): Parcelable {

    /** One trait of the item (model, backdrop, symbol of a gift), as the server lists it in metadata.attributes. */
    @Parcelize
    data class Attribute(
        val title: String,
        val value: String,
        val rarity: String
    ): Parcelable

    @Parcelize
    data class Button(
        val label: String,
        val uri: String
    ): Parcelable {

        constructor(map: Map<String, String>) : this(
            label = map["label"] ?: "",
            uri = map["uri"] ?: ""
        )
    }

    @IgnoredOnParcel
    val name: String?
        get() = strings["name"]

    @IgnoredOnParcel
    val description: String?
        get() = strings["description"]

    @IgnoredOnParcel
    val isNotRender: Boolean
        get() = strings["render_type"] == "hidden"

    /** How a gift is drawn (colours of its backdrop, its model and pattern animations), when the server describes one. */
    @Parcelize
    data class GiftLook(
        val modelUrl: String,
        val patternUrl: String,
        val center: String,
        val edge: String,
        val ink: String
    ): Parcelable

    @IgnoredOnParcel
    val gift: GiftLook? by lazy {
        val center = strings["backdrop_center"] ?: return@lazy null
        val edge = strings["backdrop_edge"] ?: return@lazy null
        val model = strings["lottie"] ?: return@lazy null
        GiftLook(model, strings["pattern_lottie"] ?: "", center, edge, strings["backdrop_pattern"] ?: "#ffffff")
    }

    @IgnoredOnParcel
    val lottie: String? by lazy {
        val originalUrl = strings["lottie"] ?: return@lazy null
        val encoded = Base64.encodeToString(originalUrl.toByteArray(), Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING).trim()
        "https://keeper.dropgrams.com/json?url=$encoded"
    }

    constructor(map: Map<String, JsonAny>) : this(
        strings = HashMap(map.mapNotNull { (key, value) ->
            value.asString()?.let { key to it }
        }.toMap()),

        buttons = map["buttons"]?.asArray()?.mapNotNull { buttonElement ->
            buttonElement.asObject()?.let { buttonMap ->
                val stringMap = buttonMap.mapNotNull { (key, value) ->
                    value.asString()?.let { key to it }
                }.toMap()
                Button(stringMap)
            }
        } ?: emptyList(),

        attributes = map["attributes"]?.asArray()?.mapNotNull { element ->
            element.asObject()?.let { obj ->
                val title = obj["trait_type"]?.asString() ?: return@let null
                val value = obj["value"]?.asString() ?: return@let null
                Attribute(title, value, obj["rarity"]?.asString() ?: "")
            }
        } ?: emptyList()
    )
}