/*
 * KasGate Pay for WooCommerce: registers KasGate Pay on the Cart and Checkout blocks.
 * Uses the WooCommerce Blocks registry and WordPress globals only. No build step, no remote code.
 * Placing the order goes through the Store API, which runs the classic gateway and redirects the
 * buyer to the hosted KasGate Pay checkout, exactly as the classic checkout does.
 */
( function () {
	'use strict';

	var registry = window.wc && window.wc.wcBlocksRegistry;
	var wcSettings = window.wc && window.wc.wcSettings;
	var element = window.wp && window.wp.element;
	var htmlEntities = window.wp && window.wp.htmlEntities;

	if ( ! registry || 'function' !== typeof registry.registerPaymentMethod || ! wcSettings || 'function' !== typeof wcSettings.getPaymentMethodData || ! element ) {
		return;
	}

	var createElement = element.createElement;
	var settings = wcSettings.getPaymentMethodData( 'kasgate_pay', {} ) || {};

	function decode( value ) {
		var text = 'string' === typeof value ? value : '';
		return htmlEntities && 'function' === typeof htmlEntities.decodeEntities ? htmlEntities.decodeEntities( text ) : text;
	}

	var title = decode( settings.title ) || 'KasGate Pay';
	var description = decode( settings.description );
	var icons = Array.isArray( settings.icons ) ? settings.icons : [];
	var features = Array.isArray( settings.supports ) ? settings.supports : [ 'products' ];

	// Same contrast aware badge markup as the classic checkout icon (see kasgate-checkout-badge.js).
	function badge() {
		var images = [];
		for ( var i = 0; i < icons.length; i++ ) {
			var icon = icons[ i ];
			if ( icon && 'string' === typeof icon.src && '' !== icon.src ) {
				images.push(
					createElement( 'img', {
						key: 'kasgate-pay-icon-' + i,
						src: icon.src,
						alt: decode( icon.alt ),
					} )
				);
			}
		}
		if ( 0 === images.length ) {
			return null;
		}
		return createElement(
			'span',
			{
				className: 'kasgate-pay-badge',
				'data-kasgate-pay-badge': '1',
				'data-kasgate-theme': 'light',
			},
			images
		);
	}

	function Label() {
		return createElement(
			'span',
			{ className: 'kasgate-pay-blocks-label', style: { display: 'inline-flex', alignItems: 'center', gap: '8px' } },
			createElement( 'span', null, title ),
			badge()
		);
	}

	function Content() {
		return createElement( 'div', { className: 'kasgate-pay-blocks-content' }, description );
	}

	registry.registerPaymentMethod( {
		name: 'kasgate_pay',
		label: createElement( Label, null ),
		content: createElement( Content, null ),
		edit: createElement( Content, null ),
		canMakePayment: function () {
			return true;
		},
		ariaLabel: title,
		supports: {
			features: features,
		},
	} );
} )();
