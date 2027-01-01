import Image from "next/image";

export function RetailProductVisual() {
  return (
    <div className="retail-product-visual" data-hero-product="">
      <div className="retail-phone">
        <div className="retail-phone-bar" aria-hidden="true"><span /></div>
        <Image
          src="/marketing/kasgate-checkout.webp"
          alt="KasGate hosted checkout showing a $12.00 USD price for coffee and pastry"
          width={560}
          height={1122}
          priority
          sizes="(min-width: 1024px) 270px, (min-width: 640px) 250px, 46vw"
        />
      </div>
      <div className="retail-counter">
        <p aria-hidden="true">At your counter</p>
        <Image
          src="/marketing/kasgate-counter.webp"
          alt="KasGate counter payment screen with a QR code for a $12.00 USD payment"
          width={640}
          height={779}
          priority
          sizes="(min-width: 1024px) 290px, (min-width: 640px) 290px, 50vw"
        />
      </div>
    </div>
  );
}
