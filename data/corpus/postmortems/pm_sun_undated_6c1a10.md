# Sun Microsystems Enterprise server cache memory flaw

- **Entity:** sun
- **Incident Date:** unknown
- **Source URL:** https://www.forbes.com/forbes/2000/1113/6613068a.html#6d1bdc036162
- **Categories:** security

---

**T**HE MYSTERIOUS GLITCH has been popping up since late last year. At a new Web company in San Francisco, a telecommunications company in the Midwest, a Baby Bell in Atlanta, anInternet domain registry on the East Coast--for no apparent reason, high-end servers made by Sun Microsystems suddenly crashed.

It happens not to all of them, and not all the time, but enough to cause problems for America Online, Ebay and dozens of other major corporate accounts, baffling Sun engineers who spent months trying to identify the problem.

Adding to the mystery is Sun's own reticence.It has never issued a warning to its customers or disclosed the flaw to new buyers. For months Sun told customers seeking a repair that they must sign a legal agreement promising to keep it secret. Many still don't dare speak out. Even now Sun hasn't published on its main Web site an official explanation of the bug.

Sun says it has finally figured out what's wrong. It is an odd problem involving stray cosmic rays and memory chips in the flagship Enterprise server line, whose models are priced at $50,000 to more than $1 million. Yet Sun won't fix all of the servers it has sold; instead it will make repairs when it deems them necessary.

"We're dealing with this on a one-to-one basis with customers who have had a problem," says John Shoemaker, the executive vice president in charge of Sun's high-end server business.

When the crashes began over a year ago, Sun believed the problem was caused not by its boxes but by some flaw in customer data centers. As the months went by and shutdowns kept happening, customers began leaking word of their predicament. Gartner Group, a research firm, put out a bulletin. *Computerworld*, a trade publication, ran a story and editorial criticizing Sun's treatment of its customers.

Suddenly Sun, a bright star in the high-tech firmament and proud of the power and reliability of its products, finds itself taking heat both for quality and for what looks like a clumsy cover-up.

It is not clear whether the snafu will slow Sun's momentum. It owns 43% of the $32 billion market for Unix servers. Sun sales grew 60% to $5 billion in the third quarter; net soared 85% to $510 million. But Wall Street won't brook any disappointments with this stock. At $117, up 70% since January, Sun shares go for 90 times this year's expected earnings.

Last November Verisign Global Registry Services, a domain name registry, was down for two hours after a crucial Sun box crashed. Verisign complained but got no explanation. Months later an executive at Verisign ran across the Gartner bulletin.

"I said to Sun, 'My God, you knew about this problem, and you didn't tell me? That's unconscionable,' " he says.Verisign still uses Sun for some tasks but has moved important systems onto IBM Unix servers.

Earlier this year Sun stopped asking aggrieved customers to sign nondisclosure agreements, Shoemaker says. He insists Sun wanted only to stop clients from disclosing secrets about Sun's products, not gag them from discussing the flaw: "In retrospect, I would not do it again."

Sun's tepid response comes despite the harsh lesson learned by Intel Corp. in late 1994, when it first played down reports of a bug in a new Pentium chip and refused to make a sweeping fix. Intel took a drubbing, issued the recall and spent $450 million making things right.

Intel's Pentium problem, moreover, involved a flaw that was mostly theoretical; it was hard to find a customer who could show that the error affected any computation. The Sun glitch, by contrast, has caused crashes at dozens of customer sites.

The problem involves "cache" memory chips, which store for instant access the most frequently needed code. In May, after months of struggling to identify the cause, Sun discovered it had been shipping servers whose cache modules contained faulty S-RAM (static random access memory) chips from a supplierit won't name.

The faulty chips are easily disrupted by stray radiation, alpha particles or cosmic rays. The trouble occurs at the bit level--a 1 turns into a 0, or vice versa.When the computer detects an error in memory, it shuts down and reboots itself. High altitude, high temperatures and other factors can contribute to the problem.

"You can run tests for a long time, and the problem doesn't happen. Then you put the machine back into its environment and you get the problem. It took us months just to figure out what was going on," says Shoemaker.

Engineers have long known that memory chips can be disrupted by radiation and other environmental factors. That is why Hewlett-Packard and IBM use error-correcting code, or ECC, which detects cache errors and restores bits that were changed by mistake.

Sun servers lack ECC protection. "Frankly, we just missed it. It's something we regret at this point," Shoemaker says. Its next high-end servers, based on a new processor called the UltraSparc III, will have ECC protection; they are to debut in mid-2001.

For now Sun is racing to deliver a new "mirrored" cache to replace defective modules in the field, although only where needed. The mirrored cache has two modules. If one fails, the other backs it up. The new modules begin shipping this month. Sun will install them, free, for customers whose machines have crashed. In the meantime some customers have fixed the problem by installing special software that can find and correct memory errors.

At BellSouth Technology Service Sun has already replaced modules on servers that crashed, says Richard Liddell, a BellSouth vice president. But a dot-com in San Francisco has been waiting weeks for a repair. It bought a Sun 6500 server to run the database that is core to its business. The server crashed and rebooted four times over a few months.

"It's ridiculous. I've got a $300,000 server that doesn't work.The thing should be bulletproof," says the firm's president.

A major telecommunications company endured repeated crashes on Sun servers. It recently committed to buy its next batch of Unix servers from HP. While no one has reported a consequential data loss from a crash, one Sun customer claims to have spent $3 million trying to diagnose and fix the problem, according to Gartner Group.

News of the glitch, which has spread over online forums, has set other Sun clients on edge. "We're all living in fear of this," says a Webmaster at a dot-com that uses Sun.

Shoemaker says Sun has spent tens of millions of dollars on the problem and put in countless hours individually briefing customers all over the world. Every Monday, Wednesday and Friday Shoemaker reviews the latest "red alerts" with Sun President Edward Zander and Chief Executive Scott McNealy to assess the damage.

Right now Sun has compiled a list of customers who need cache replacements. Clients will have to be patient. "We're a few months away from working our way out of this thing," Shoemaker says.

But Sun's simmering image problem could heat up if a really high-profile crash or two occurs in coming months. Lawyers at Milberg, Weiss, the San Diego firm notorious for shareholder suits, are ready to pounce on any stock price drop.

Some things are best not swept under rugs.